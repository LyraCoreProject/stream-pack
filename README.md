# stream-pack

This experiment is separate from LyraCore 0.1. Use an unmodified build 5875 client to play on LyraCore.

`stream-pack.py` prepares a World of Warcraft 1.12.1 client's `Data` folder so a server can stream
it to the [benilla](https://github.com/samwhosung/benilla) client over HTTP. No game files are in
this repository: each server operator runs the script on a client they own.

## What it does

1. It writes every archive benilla mounts, in benilla's mount order, without the copies that a
   higher patch replaces. A streaming client never reads those copies. The kept files are copied
   byte for byte, in their original order.
2. With `--zstd`, it stores every file again in 64 KiB zstd sectors. The files stay the same.
3. With `--vorbis`, it stores every WAV sound again as Ogg Vorbis. This changes the sounds slightly.
4. It writes `manifest.txt`, the list of archives that benilla reads.

The archives keep their names, and every file keeps its name. The archives are still MPQ, so
benilla finds files by name hash as before.

## Requirements

- Python 3.14 or later. The `--zstd` option uses the standard library's `compression.zstd`.
- `ffmpeg` with `libvorbis`, for `--vorbis` only.
- A benilla build with streaming support. This support is in development and is not yet in
  upstream benilla. Archives made with `--zstd` or `--vorbis` can only be read by benilla. The
  original 1.12.1 client cannot read them.

## Usage

```sh
python3 -I stream-pack.py /path/to/client/Data /srv/benilla/Data                     # plain
python3 -I stream-pack.py --zstd /path/to/client/Data /srv/benilla/Data              # + zstd
python3 -I stream-pack.py --zstd --vorbis /path/to/client/Data /srv/benilla/Data     # + Vorbis
```

`--zstd=LEVEL` sets the zstd level (default 19). `--vorbis=Q` sets the Vorbis quality (default 4).
The script uses up to 12 worker processes. A full pack with `--zstd --vorbis` takes a few minutes.

## Serving the output

Serve the output folder over HTTP. The server must answer `Range` requests with
`206 Partial Content`; nginx and most static file servers do. Then start benilla with
`WOW_DATA_URL` set to the folder's URL.

To limit what each client can take, limit connections and rate per client. For example, in nginx:

```nginx
limit_conn_zone $binary_remote_addr zone=perclient:1m;

location /Data/ {
    limit_conn perclient 8;   # benilla opens at most 6 connections
    limit_rate 512k;          # per connection
}
```

A client can also limit itself with `WOW_STREAM_RATE=<KiB/s>`. benilla downloads the boot files at
full speed and applies the limit after them.

## File lists

benilla fetches files ahead of need from plain lists that the server publishes beside
`manifest.txt`. Each line is one archive path:

| List | When benilla fetches it |
|---|---|
| `boot.txt` | Before anything else reads. |
| `glue.txt` | At character select. |
| `world.txt` | At world entry. The loading screen waits for it. |
| `zone-<id>.txt` | When the server names a zone (`SMSG_INIT_WORLD_STATES`). The loading screen waits for it. |
| `prefetch.txt` | In the background, behind the game's own reads. |

To make the lists, play with `WOW_STREAM_RECORD=<folder>`. benilla writes one list per phase and
zone into that folder. You can merge lists from several sessions and edit them by hand.

## Measured results

Measured on one 1.12.1 install. All 79,737 files of the packed result were read through benilla's
own code: every file is byte-identical except the converted sounds, and every converted sound
decodes at its original length. A captured game frame from the packed data is pixel-identical to
one from the original install.

| | Install on disk | Download for one recorded Elwynn session |
|---|---|---|
| Original install | 5,015 MB | 414 MB |
| Plain | 3,706 MB | 410 MB |
| `--zstd` | 3,355 MB | 371 MB |
| `--zstd --vorbis` | 2,564 MB | 341 MB |

The session download counts every archive's index tables and every 64 KiB chunk that the
session's files touch. It does not include background prefetch.

By content type, from the plain pack to `--zstd --vorbis`:

| Content | Plain | `--zstd --vorbis` |
|---|---|---|
| Sounds (WAV) | 939 MB | 127 MB |
| Terrain | 1,068 MB | 914 MB |
| Textures | 835 MB | 765 MB |
| Buildings | 371 MB | 326 MB |
| Models | 248 MB | 196 MB |
| Music (MP3) | 211 MB | 207 MB |

Textures are not converted. Stored again as JPEG XL with every mip level, they came out 4% smaller
in total at a visible loss of terrain detail, or larger than no conversion at a quality close to
the original.

## License

MIT OR Apache-2.0, at your option. See `LICENSE-MIT` and `LICENSE-APACHE`.

## LyraCore community

[Website](https://lyracoreproject.github.io/) · [Docs](https://lyracoreproject.github.io/docs/) · [Discord](https://discord.gg/Gakp3XF3D4)

This project is not affiliated with, endorsed by or sponsored by Blizzard Entertainment, Inc. World of Warcraft is a trademark of Blizzard Entertainment, Inc. LyraCore ships no game client and no game files: you need your own 1.12.1 client.
