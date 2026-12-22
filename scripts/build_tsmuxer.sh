#!/bin/sh
# Builds tsMuxeR versions for tsmuxer_rebuild.py (macOS and Linux).
# Needs git, a C++ compiler, cmake, pkg-config, freetype and zlib:
#   Debian/Ubuntu: apt install git g++ cmake pkgconf libfreetype-dev zlib1g-dev
#   macOS:         brew install cmake pkgconf freetype
#
#   build_tsmuxer.sh FOLDER [TAG...]
#
# Without tags: the versions that have a different output. With tags: these
# releases of https://github.com/teaching-droid/tsMuxer, where the development
# continued after 2.7.0. Only useful for releases after v4.0.0: v2.8.0 up to
# v2.18.16 have the same output as 2.7.0, v2.19 the same as v2.20.0 and v3 the
# same as v4.0.0. "latest" is the last release and "all" is every release.
#
# The folder gets one executable per version, tried in the order of the names.
set -e
[ -n "$1" ] || { echo "Usage: $0 FOLDER [TAG...]" >&2; exit 1; }
for tool in git c++ cmake pkg-config; do
	command -v $tool > /dev/null || { echo "Missing: $tool" >&2; exit 1; }
done
pkg-config --exists freetype2 || { echo "Missing: freetype headers" >&2; exit 1; }
mkdir -p "$1"
out=$(cd "$1" && pwd)
shift
src=$out/source
jobs=4
[ -d "$src/.git" ] || git clone -q https://github.com/justdan96/tsMuxer.git "$src"

compat=
if [ "$(uname)" = Darwin ]; then
	# removed from the macOS SDK
	compat="-Dstat64=stat -Dfstat64=fstat -Dlseek64=lseek -Dopen64=open"
fi

checkout() {  # name commit
	[ -d "$out/build-$1" ] ||
		git -C "$src" worktree add -q --detach "$out/build-$1" "$2"
}

# 2.6.15: the code as it was first published, same output as 2.6.12
build_2_6_15() {
	checkout 2.6.15 9984797
	cd "$out/build-2.6.15"
	header=tsMuxer/src/psgStreamReader.h
	sed 's/^class text_subtitles::\([A-Za-z]*\);/namespace text_subtitles { class \1; }/' \
		$header > header.tmp && mv header.tmp $header
	flags="-std=c++14 -O2 -w -fsigned-char $compat -DLIBMEDIATION_API= -DDISABLE_LOG_SUPPORT"
	if [ "$(uname)" = Darwin ]; then flags="$flags -DMAC"; else flags="$flags -DLINUX"; fi
	flags="$flags -Ilibmediation -ItsMuxer/src $(pkg-config --cflags freetype2)"
	mkdir -p objects
	find libmediation tsMuxer/src -name '*.cpp' |
		grep -v -i 'win32\|stdafx\|vodCoreContext\|vodTransport' |
		FLAGS="$flags" xargs -P "$jobs" -n 1 sh -c '
			c++ $FLAGS -c "$0" -o "objects/$(echo "$0" | tr / _).o"'
	c++ objects/*.o $(pkg-config --libs freetype2) -lz -lpthread \
		-o "$out/tsmuxer-1-2.6.15"
}

build_cmake() {  # name commit executable
	# "set -e" does not work here: the caller tests the result
	checkout "$1" "$2" &&
	cmake -S "$out/build-$1" -B "$out/build-$1/build" -DTSMUXER_GUI=OFF \
		-DCMAKE_BUILD_TYPE=Release -DCMAKE_POLICY_VERSION_MINIMUM=3.5 \
		"-DCMAKE_CXX_FLAGS=-w $compat" > "$out/build-$1.log" 2>&1 &&
	cmake --build "$out/build-$1/build" -j "$jobs" --target tsmuxer \
		>> "$out/build-$1.log" 2>&1 &&
	cp "$out/build-$1/build/tsMuxer/tsmuxer" "$out/$3"
}

build_fork() {  # tags
	git -C "$src" remote get-url fork > /dev/null 2>&1 ||
		git -C "$src" remote add fork https://github.com/teaching-droid/tsMuxer.git
	git -C "$src" fetch -q --tags fork
	releases=$(git -C "$src" tag -l 'v[0-9]*' --sort=version:refname)
	tags=
	for tag in "$@"; do
		case $tag in
			all) tags="$tags $releases" ;;
			latest) tags="$tags $(echo "$releases" | tail -n 1)" ;;
			*) tags="$tags $tag" ;;
		esac
	done
	for tag in $tags; do
		# 9-v02.08.00: sorted by version
		name=9-v$(echo "${tag#v}" | awk -F. '{printf "%02d.%02d.%02d", $1, $2, $3}')
		( build_cmake "$name" "$tag" "tsmuxer-$name" ) || failed="$failed $tag"
	done
}

finish() {
	ls "$out"/tsmuxer-*
	[ -z "$failed" ] || { echo "Failed to build:$failed" >&2; exit 1; }
	exit 0
}

failed=
if [ $# -gt 0 ]; then
	build_fork "$@"
	finish
fi
( build_2_6_15 ) || failed="$failed 2.6.15"
# later versions with a different output
while read -r name commit; do
	( build_cmake "$name" "$commit" "tsmuxer-$name" ) < /dev/null ||
		failed="$failed $name"
done <<END
2-2020-08 637b604
3-2022-05 5791abe^
4-2022-06 906638b
5-2022-11 147d066
6-2023-05 2ec49e7^
7-2023-06 206fffc
8-2.7.0 2.7.0
END
build_fork v2.20.0 v4.0.0
finish
