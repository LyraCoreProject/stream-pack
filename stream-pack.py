#!/usr/bin/env python3
"""Prepare a 1.12.1 client's `Data` folder for streaming to benilla, without shipping game files.

    python3 -I stream-pack.py [--zstd[=LEVEL]] [--vorbis[=Q]] <client Data> <output>

Each server operator runs this on their own client. It writes every archive benilla mounts, in
benilla's mount order (`VANILLA_BASE_ORDER` in benilla's crates/benilla-formats/src/lib.rs, then `patch.MPQ`
and `patch-?.MPQ`), less the copies a higher archive replaces: those are never read, so a streaming
client never needs them. What is kept is copied byte for byte, its compression untouched, so each
file reads back exactly as from the original install. Hash tables keep their slots (a dropped entry
becomes a deleted slot), because a file's slot comes from its name, which the archives mostly do
not list. `(attributes)` is dropped, as it indexes the old block table; `(listfile)` stays.

`--zstd` (level 19 unless given) stores every file again in 64 KiB zstd sectors, which only
benilla reads (the sector method byte 0x04): each file still reads back exactly as from the
install, in fewer bytes. It runs on every core and takes a while.

`--vorbis` (quality 4 unless given) changes files: it stores every WAV again as Ogg Vorbis, with
`ffmpeg`, where that shrinks it, and only benilla reads the result. Textures stay as they are:
stored again as JPEG XL they came out 4% smaller in all at a visible cost, or larger at a
quality close to the original, as their DXTC already packs well under zstd.

It also writes `manifest.txt`, the archive list benilla reads. Serve the output folder over HTTP
with Range support and point benilla at it (`WOW_DATA_URL`). The file lists that make streaming
smooth (`boot.txt`, `world.txt`, `zone-<id>.txt`) come from playing with `WOW_STREAM_RECORD`.
"""
import concurrent.futures
import os
import struct
import subprocess
import sys
import zlib

# Mount order, lowest priority first; patches by case-folded name, as benilla mounts them.
BASE_ORDER = ["dbc.MPQ", "speech.MPQ", "fonts.MPQ", "interface.MPQ", "misc.MPQ", "sound.MPQ",
              "wmo.MPQ", "terrain.MPQ", "texture.MPQ", "model.MPQ"]
SIGNATURE = 0x1A51504D
EXISTS, DELETE_MARKER, ENCRYPTED = 0x80000000, 0x02000000, 0x00010000
HASH_EMPTY, HASH_DELETED = 0xFFFFFFFF, 0xFFFFFFFE


def crypt_table():
    table, seed = [0] * 0x500, 0x00100001
    for i in range(0x100):
        for j in range(5):
            seed = (seed * 125 + 3) % 0x2AAAAB
            hi = (seed & 0xFFFF) << 16
            seed = (seed * 125 + 3) % 0x2AAAAB
            table[i + j * 0x100] = hi | (seed & 0xFFFF)
    return table


T, M = crypt_table(), 0xFFFFFFFF


def name_hash(name, kind):
    s1, s2 = 0x7FED7FED, 0xEEEEEEEE
    for ch in name.upper().encode():
        s1 = (T[kind + ch] ^ (s1 + s2)) & M
        s2 = (ch + s1 + s2 + (s2 << 5) + 3) & M
    return s1


def crypt(words, key, decrypting):
    seed, out = 0xEEEEEEEE, []
    for v in words:
        seed = (seed + T[0x400 + (key & 0xFF)]) & M
        c = v ^ ((key + seed) & M)
        out.append(c)
        plain = c if decrypting else v
        key = (((~key << 0x15) & M) + 0x11111111 | (key >> 0x0B)) & M
        seed = (plain + seed + (seed << 5) + 3) & M
    return out


HASH_KEY = name_hash("(hash table)", 0x300)
BLOCK_KEY = name_hash("(block table)", 0x300)
ATTRIBUTES = (name_hash("(attributes)", 0x100), name_hash("(attributes)", 0x200))
LISTFILE = (name_hash("(listfile)", 0x100), name_hash("(listfile)", 0x200))


def mount_order(data):
    names = sorted(n for n in os.listdir(data) if os.path.isfile(os.path.join(data, n)))
    find = lambda want: next((n for n in names if n.lower() == want.lower()), None)
    order = [n for n in (find(b) for b in BASE_ORDER) if n]
    if find("patch.MPQ"):
        order.append(find("patch.MPQ"))
    patches = [n for n in names if n.lower().startswith("patch-") and n.lower().endswith(".mpq")
               and len(n) == len("patch-?.mpq")]
    order += sorted(patches, key=str.lower)
    if find("speech2.MPQ"):
        order.append(find("speech2.MPQ"))
    return order


def read_tables(path):
    with open(path, "rb") as f:
        head = f.read(32)
        sig, hsize, _, version, shift, hpos, bpos, hcount, bcount = struct.unpack("<3I2H4I", head)
        if sig != SIGNATURE or version > 1:
            sys.exit(f"{path}: not an MPQ at offset 0 in format 1 or 2")
        if version == 1:
            # Format 2 adds a high-offset block table and high bits for the table offsets; an
            # archive under 4 GiB that uses none of them reads as format 1, and is written so.
            hi_block, hash_hi, block_hi = struct.unpack("<QHH", f.read(12))
            if hi_block or hash_hi or block_hi:
                sys.exit(f"{path}: uses format 2's high offsets, which this does not carry over")
        f.seek(hpos)
        hashes = crypt(list(struct.unpack(f"<{hcount * 4}I", f.read(hcount * 16))), HASH_KEY, True)
        f.seek(bpos)
        blocks = crypt(list(struct.unpack(f"<{bcount * 4}I", f.read(bcount * 16))), BLOCK_KEY, True)
    return shift, [hashes[i * 4 : i * 4 + 4] for i in range(hcount)], \
        [blocks[i * 4 : i * 4 + 4] for i in range(bcount)]


COMPRESS, IMPLODE, SECTOR_CRC = 0x200, 0x100, 0x04000000
# A rewritten file's sectors: 64 KiB (512 << 7), a streamed chunk's size. Each is zstd under
# `--zstd`, with the method byte benilla reads as zstd (0x04, no MPQ codec), else zlib (0x02);
# a sector that would not shrink is stored verbatim, as MPQ does.
REWRITE_SECTOR_SHIFT, ZSTD_METHOD, ZLIB_METHOD = 7, 0x04, 0x02
# Files handed to the worker processes at once: bounds the bytes in flight.
BATCH = 256
MAX_WORKERS = 12
# Times a batch is run again on a fresh pool when a worker dies.
RETRIES = 3


def plain_bytes(raw, size, flags, sector):
    """A file's uncompressed bytes from its stored ones: 1.12.1's sectors are zlib or verbatim."""
    if not flags & COMPRESS:
        return raw[:size]
    count = (size + sector - 1) // sector
    offs = struct.unpack(f"<{count + 1}I", raw[: (count + 1) * 4])
    out = bytearray()
    for i in range(count):
        want = min(sector, size - i * sector)
        part = raw[offs[i] : offs[i + 1]]
        if len(part) >= want:
            out += part[:want]
        elif part[0] == 0x02:
            out += zlib.decompress(part[1:])
        else:
            raise ValueError(f"sector codec 0x{part[0]:02X}, which 1.12.1 data does not use")
    if len(out) != size:
        raise ValueError(f"inflates to {len(out)} bytes, not {size}")
    return bytes(out)


def to_vorbis(data, quality):
    """A WAV as Ogg Vorbis (`--vorbis`), which benilla decodes as it does the WAV; anything else,
    or a sound that would not shrink, unchanged."""
    if data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        return data, False
    out = subprocess.run(["ffmpeg", "-v", "error", "-f", "wav", "-i", "pipe:0", "-c:a", "libvorbis",
                          "-q:a", str(quality), "-f", "ogg", "pipe:1"],
                         input=data, capture_output=True)
    if out.returncode or not out.stdout or len(out.stdout) >= len(data):
        return data, False
    return out.stdout, True


def restore(job):
    """A file stored again (`--zstd`, `--vorbis`): its new bytes, size and flags, and
    which conversion it took."""
    raw, size, flags, old_sector, level, vorbis = job
    data = plain_bytes(raw, size, flags, old_sector)
    took = None
    if vorbis is not None:
        data, converted = to_vorbis(data, vorbis)
        took = "vorbis" if converted else took
    if level is not None:
        from compression import zstd

        pack = lambda chunk: bytes([ZSTD_METHOD]) + zstd.compress(chunk, level=level)
    else:
        pack = lambda chunk: bytes([ZLIB_METHOD]) + zlib.compress(chunk, 9)
    sector = 512 << REWRITE_SECTOR_SHIFT
    parts = []
    for i in range(0, len(data), sector):
        chunk = data[i : i + sector]
        packed = pack(chunk)
        parts.append(packed if len(packed) < len(chunk) else chunk)
    offs = [(len(parts) + 1) * 4]
    for part in parts:
        offs.append(offs[-1] + len(part))
    body = struct.pack(f"<{len(offs)}I", *offs) + b"".join(parts)
    return body, len(data), (flags | COMPRESS) & ~(SECTOR_CRC | IMPLODE), took


def main():
    args = sys.argv[1:]
    level = vorbis = None
    while args and args[0].startswith("--"):
        flag, _, value = args.pop(0).partition("=")
        if flag == "--zstd":
            level = int(value or 19)
        elif flag == "--vorbis":
            vorbis = int(value or 4)
        else:
            sys.exit(f"unknown option {flag}\n{__doc__}")
    rewrite = level is not None or vorbis is not None
    if len(args) != 2:
        sys.exit(__doc__)
    data, out = args
    order = mount_order(data)
    if not order:
        sys.exit(f"no 1.12.1 archives in {data}")
    os.makedirs(out, exist_ok=True)
    # Capped: each worker may run an encoder holding a large texture, and memory runs out first.
    workers = min(os.cpu_count() or 1, MAX_WORKERS)
    pool = concurrent.futures.ProcessPoolExecutor(workers) if rewrite else None
    converted = {"vorbis": 0}

    # Highest priority first: an entry is dead when a higher archive already holds its name.
    seen = set()
    total_in = total_out = 0
    for name in reversed(order):
        src = os.path.join(data, name)
        shift, hashes, blocks = read_tables(src)
        keep = []  # (slot, old block index)
        for slot, (a, b, locale, index) in enumerate(hashes):
            if index in (HASH_EMPTY, HASH_DELETED) or index >= len(blocks):
                continue
            if (a, b) == ATTRIBUTES:
                continue
            flags = blocks[index][3]
            if not flags & EXISTS:
                continue
            if flags & ENCRYPTED:
                sys.exit(f"{name}: an encrypted file, which 1.12.1 data does not have")
            key = (a, b, locale & 0xFFFF)
            if (a, b) != LISTFILE and key in seen:
                continue
            seen.add(key)
            keep.append((slot, index))

        # The kept files, back to back after the tables, in their original order: an archive keeps
        # related files together, so a streamed chunk carries neighbours read together. Each is
        # copied whole, its bytes untouched, or under `--zstd` stored again in zstd sectors.
        keep.sort(key=lambda kept: blocks[kept[1]][0])
        header_size = 32
        hash_pos = header_size
        block_pos = hash_pos + len(hashes) * 16
        tables_end = block_pos + len(keep) * 16
        new_blocks, moved = [], {}
        dst = os.path.join(out, name)
        with open(src, "rb") as fin, open(dst, "wb") as fout:
            fout.write(bytes(tables_end))  # the header and tables, written once the data is
            pos = tables_end
            for start in range(0, len(keep), BATCH):
                batch = keep[start : start + BATCH]
                raws = []
                for slot, index in batch:
                    file_pos, csize, size, flags = blocks[index]
                    fin.seek(file_pos)
                    raws.append(fin.read(csize))
                if not rewrite:
                    results = [(raw, blocks[index][2], blocks[index][3], None)
                               for raw, (_, index) in zip(raws, batch)]
                else:
                    jobs = [(raw, blocks[index][2], blocks[index][3], 512 << shift, level, vorbis)
                            for raw, (_, index) in zip(raws, batch)]
                    # An empty file (a delete marker among them) has no bytes to store again.
                    for attempt in range(RETRIES + 1):
                        try:
                            done = list(pool.map(restore, [j for j in jobs if j[1] > 0]))
                            break
                        except concurrent.futures.process.BrokenProcessPool:
                            # A worker died outright (seen now and then, not tied to a file):
                            # a fresh pool, and the batch again.
                            if attempt == RETRIES:
                                raise
                            print(f"{name}: a worker died, batch at file {start} retried",
                                  flush=True)
                            pool = concurrent.futures.ProcessPoolExecutor(workers)
                    done = iter(done)
                    results = [next(done) if j[1] > 0 else (j[0], j[1], j[2], None) for j in jobs]
                for (slot, index), (body, size, flags, took) in zip(batch, results):
                    if took:
                        converted[took] += 1
                    moved[slot] = len(new_blocks)
                    new_blocks.append([pos, len(body), size, flags])
                    fout.write(body)
                    pos += len(body)
            # Every slot keeps its place: a kept entry points at its new block, a dropped one is
            # a deleted slot, so probe chains through it still reach what lies beyond.
            new_hashes = [list(h) for h in hashes]
            for slot, h in enumerate(new_hashes):
                if h[3] not in (HASH_EMPTY, HASH_DELETED):
                    h[3] = moved.get(slot, HASH_DELETED)
            fout.seek(0)
            fout.write(struct.pack("<3I2H4I", SIGNATURE, header_size, pos, 0,
                                   REWRITE_SECTOR_SHIFT if rewrite else shift,
                                   hash_pos, block_pos, len(new_hashes), len(new_blocks)))
            flat = [w for h in new_hashes for w in h]
            fout.write(struct.pack(f"<{len(flat)}I", *crypt(flat, HASH_KEY, False)))
            flat = [w for blk in new_blocks for w in blk]
            fout.write(struct.pack(f"<{len(flat)}I", *crypt(flat, BLOCK_KEY, False)))
        size_in, size_out = os.path.getsize(src), os.path.getsize(dst)
        total_in += size_in
        total_out += size_out
        print(f"{name:16} {len(keep):>7} files  {size_in / 1048576:>8.0f} MB -> {size_out / 1048576:>6.0f} MB",
              flush=True)

    with open(os.path.join(out, "manifest.txt"), "w") as f:
        f.write("\n".join(order) + "\n")
    print(f"{'total':16} {'':>13}  {total_in / 1048576:>8.0f} MB -> {total_out / 1048576:>6.0f} MB"
          f" ({total_out / total_in * 100:.0f}%), manifest.txt written")
    if vorbis is not None:
        print(f"converted: {converted['vorbis']} sounds to Ogg Vorbis")

if __name__ == "__main__":
    main()
