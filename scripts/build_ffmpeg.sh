#!/bin/sh
# Builds FFmpeg versions for tsmuxer_rebuild.py (macOS and Linux): only what is
# needed to copy the tracks of an .m2ts file. Needs git, a C compiler and make.
#
#   build_ffmpeg.sh FOLDER [VERSION...]
#
# Use the same folder as for build_tsmuxer.sh. Without versions: one of each
# group of releases with the same output for Blu-ray discs, tested from 1.0 on.
# 2.1 does not build. 2.3 and 2.4 only differ from 2.5 for HEVC: these are from
# before there were UHD discs.
set -e
[ -n "$1" ] || { echo "Usage: $0 FOLDER [VERSION...]" >&2; exit 1; }
for tool in git cc make; do
	command -v $tool > /dev/null || { echo "Missing: $tool" >&2; exit 1; }
done
mkdir -p "$1"
out=$(cd "$1" && pwd)
shift
[ $# -gt 0 ] || set -- 1.2 1.2.12 2.0 2.0.7 2.2 2.5 2.6 2.7 3.0 \
	4.0 4.1 4.2 4.3 5.1 6.1 7.1 8.1

options="--disable-asm --disable-autodetect --disable-everything
--disable-debug --disable-doc --disable-network --disable-ffplay
--disable-ffprobe --disable-ffserver --disable-iconv --disable-bzlib
--disable-lzma --disable-zlib --disable-securetransport --disable-videotoolbox
--disable-audiotoolbox --disable-sdl2 --disable-sdl --disable-vda
--disable-xlib --enable-protocol=file --enable-demuxer=mpegts
--enable-muxer=mpegts --enable-parser=h264,hevc,vc1,mpegvideo,dca,ac3,mlp
--enable-decoder=h264,hevc,vc1,mpeg2video,dca,ac3,eac3,truehd,pcm_bluray,pgssub
--enable-bsf=h264_mp4toannexb,hevc_mp4toannexb,extract_extradata,null"

build() (  # version
	folder=$out/build-ffmpeg-$1
	log=$out/build-ffmpeg-$1.log
	rm -rf "$folder"
	git clone -q -c advice.detachedHead=false --depth 1 -b "n$1" \
		https://github.com/FFmpeg/FFmpeg.git "$folder" 2> "$log" || exit 1
	cd "$folder"
	# old versions leave these variables undefined: they crash when seeking
	sed 's/define av_uninit(x) .*/define av_uninit(x) x=0/' \
		libavutil/attributes.h > attributes.tmp
	mv attributes.tmp libavutil/attributes.h
	# the code of old versions gives errors with new compilers
	cat > cc.sh <<-'END'
		#!/bin/sh
		exec cc "$@" -w -fcommon -Wno-error=implicit-function-declaration \
			-Wno-error=int-conversion -Wno-error=incompatible-pointer-types
	END
	chmod +x cc.sh
	set -- $options
	# each version knows other options: leave out the unknown ones
	until ./configure --cc="./cc.sh" "$@" >> "$log" 2>&1; do
		unknown=$(sed -n 's/^Unknown option "\(.*\)"\..*/\1/p' "$log" | tail -n 1)
		[ -n "$unknown" ] || exit 1
		count=$#
		for option in "$@"; do
			shift
			[ "$option" = "$unknown" ] || set -- "$@" "$option"
		done
		[ $# -lt $count ] || exit 1
	done
	make -j "${JOBS:-4}" ffmpeg >> "$log" 2>&1 || exit 1
	cp ffmpeg "$out/ffmpeg-$version"
	cd "$out"
	rm -rf "$folder" "$log"
)

failed=
for version in "$@"; do
	echo "FFmpeg $version"
	# "set -e" does not work here: the build tests the results itself
	build "$version" || failed="$failed $version"
done
ls "$out"/ffmpeg-*
[ -z "$failed" ] || { echo "Failed to build:$failed (see the log files)" >&2; exit 1; }
