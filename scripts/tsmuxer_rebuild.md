# Rebuilding tsMuxeR and FFmpeg samples

`tsmuxer_rebuild.py` rebuilds `.m2ts` samples of Blu-ray releases that were
made with tsMuxeR or FFmpeg, from the existing SRS file and the disc. `srs.py`
can't do this: it says "Unable to locate track signature".

The setup below gets the versions with different output. It is only needed
once. FFmpeg is only used for the few samples that are made with it: the script
says so when it is missing.

## Windows

64-bit Windows with [Python 3](https://www.python.org/downloads/). In a
Command Prompt in the pyrescene folder:

    powershell -ExecutionPolicy Bypass -File scripts\setup_tsmuxer.ps1

This downloads tsMuxeR to `C:\tsmuxer` (add `-Folder D:\tsmuxer` for another
place) and creates `rebuild.cmd` there:

    C:\tsmuxer\rebuild.cmd sample.srs D:\disc.iso -o output

Run the setup again after moving the pyrescene folder.

There are no downloads of the old FFmpeg versions. For samples made with FFmpeg,
use the instructions for Linux in
[WSL](https://learn.microsoft.com/windows/wsl/install).

## macOS

Install the Xcode command line tools and, with [Homebrew](https://brew.sh),
the other requirements. Then build tsMuxeR and FFmpeg in the pyrescene folder:

    xcode-select --install
    brew install python cmake pkgconf freetype
    scripts/build_tsmuxer.sh ~/tsmuxer
    scripts/build_ffmpeg.sh ~/tsmuxer

Rebuild a sample:

    python3 scripts/tsmuxer_rebuild.py sample.srs disc.iso -t ~/tsmuxer -o output

## Linux

Debian and Ubuntu, other distributions have packages with similar names:

    sudo apt install python3 git g++ cmake pkgconf libfreetype-dev zlib1g-dev
    scripts/build_tsmuxer.sh ~/tsmuxer
    scripts/build_ffmpeg.sh ~/tsmuxer

Rebuild a sample:

    python3 scripts/tsmuxer_rebuild.py sample.srs disc.iso -t ~/tsmuxer -o output

## Usage

The disc can be an ISO file, the first file of a RAR set, the folder of an
extracted disc or an `.m2ts` file.

- `--temp FOLDER`: place for temporary files. The film is copied up to the end
  of the sample: a sample late in the film can need 25 GB or more, and twice
  that when it is one part of a split film. The system's temporary folder is
  used by default. On Linux this can be in memory, so use this option there.
  For FFmpeg samples only the part with the sample is copied.
- `--stream 00001.m2ts`: only use this file of the disc. By default these are the
  largest one and all others that are at least half its size: every episode of a
  TV disc is tried.
- `-y`: overwrite an existing sample.

The sample is only written when its size and CRC32 match the SRS file.

## When no settings are found

- The sample can be made with another tool. "other output format" for all
  versions points to that.
- Cuts must start and end on a whole second.
- The tracks must be in the order of the disc. Tracks can be missing.
- FFmpeg samples must start at a multiple of 5 seconds. A whole minute is found
  fast, but trying all cuts of a film can take more than an hour.
