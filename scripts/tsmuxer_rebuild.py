#!/usr/bin/env python3
# -*- coding: utf-8 -*-

# Copyright (c) 2026 pyReScene
#
# Permission is hereby granted, free of charge, to any person
# obtaining a copy of this software and associated documentation
# files (the "Software"), to deal in the Software without
# restriction, including without limitation the rights to use,
# copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the
# Software is furnished to do so, subject to the following
# conditions:
#
# The above copyright notice and this permission notice shall be
# included in all copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND,
# EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES
# OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND
# NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT
# HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY,
# WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING
# FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR
# OTHER DEALINGS IN THE SOFTWARE.

"""Rebuild .m2ts samples that were cut with tsMuxeR or FFmpeg from an existing
SRS.

Such a sample is not a byte exact cut of the disc, so srs.py can't find it.
tsMuxeR is deterministic though: the same version with the same settings
creates the same file. This script searches for them:

 1) The SRS signature is the first 256 bytes of the sample. Every tsMuxeR
    version makes a short test cut at the start of the main file: except for
    the time stamps it must have the same first 256 bytes. This leaves the
    possible versions, tracks and languages.
 2) The arrival time stamp of the first packet in the signature gives the
    first video frame, and so the cut start.
 3) A longer cut shows at what time the sample size is reached: the cut end.
 4) Full cuts are made with the remaining setting combinations until the
    size and CRC32 of the SRS match. All versions are tried with the most
    likely and earliest cut starts first: a late one needs a large part of
    the main file.

Samples can also be one of the files that tsMuxeR makes with its split option.
The step between the first two time stamps shows this. The main file is then
split like that from its start, until the part that is the sample.

The clock of the sample can also have a custom start time. The GUI sets it to
the start time of a playlist when that is opened, and it can be entered. When
nothing else is found, the start times of the playlists on the disc and all
whole seconds are tried.

Samples made with FFmpeg ("-c copy") have its name in the signature, but nothing
that tells the cut start. For each round cut start the length follows from the
sample size and the bitrate of the main file. The most round ones that fit are
tried first: a test cut shows the exact length, which must be a whole number of
seconds. Only the start of the main file and the part with the cut are copied.

tsMuxeR and FFmpeg are not included. setup_tsmuxer.ps1 downloads the tsMuxeR
versions with different output on Windows, build_tsmuxer.sh and build_ffmpeg.sh
build the versions on macOS and Linux.

Example:
  tsmuxer_rebuild.py sample.srs disc.iso -t ~/tsmuxer -o output/
"""

import argparse
import itertools
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
from collections import Counter, namedtuple
from math import ceil, floor
from zlib import crc32

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                ".."))

from rescene.rarstream import RarStream
from rescene.utility import is_rar
from resample.main import FileType, file_type_info, sample_class_factory

SECTOR = 2048
PACKET = 192
ATS_WRAP = 2 ** 30
CLOCK = 90000
# time stamp tsMuxeR gives to the start of the main file:
# until 2022-05-29, until 2022-11-22 and after that
PTS_OFFSETS = (378000000, 900000, 54000000)
VBV = 45000  # 500 ms: the clock starts this much before the first frame
# from the first packet (PAT) to the packet with the first PCR
FIRST_PCR_DISTANCE = 22500
# what the first PCR is the time of, depending on the version
FRAME_AFTER = "first frame after the cut start"  # until 2.8.0
FRAME_BEFORE = "key frame before the cut start"  # e.g. 4.0.0
AUDIO_AFTER = "first audio frame after the cut start"  # e.g. 2.20.0
SPLIT_PART = "part of a split main file"
MAX_AUDIO_FRAME = 0.035
MAX_SPLIT_OPTIONS = 12
START_TIME_CLOCK = 45000
# largest normal step between the time stamps of two packets
MAX_TIME_STEP = 1 << 24
OVERFLOW_PACKETS = 1 << 17  # at the end of the file, more than one block
MAX_START_TIME = 2 ** 31 - 1  # limit of the GUI
# the first frame of a cut can be some frames after the cut start
MAX_FIRST_FRAME = 0.5
CALIBRATION_STARTS = (7, 11, 16)
TEST_SECONDS = 3
# FFmpeg samples
TIMELINE_STEP = 1 << 23
CALIBRATION_SECONDS = 10
LEAD_SECONDS = 10  # main file data copied before the cut start
MAX_ESTIMATE_ERROR = 0.03
MAX_LENGTH_ERROR = 0.2
MAX_SIZE_DIFFERENCE = 0.002  # between similar versions
# part of the largest stream: smaller ones are extras and not an episode
MIN_MAIN_SIZE = 0.5
MARGIN_SECONDS = 20  # main file data copied after the cut end

Track = namedtuple("Track", "pid codec delay fps")
Muxer = namedtuple("Muxer", "path hdmv_option name")
Settings = namedtuple("Settings", "muxer tracks languages fps sei timeshift "
                      "start_time")
Settings.__new__.__defaults__ = (0,)  # 45 kHz, 0: default of the version
Format = namedtuple("Format", "settings pts_offset step whole_ticks")
CutStart = namedtuple("CutStart", "seconds option fraction")

class RebuildError(Exception):
	pass

# Blu-ray disc image ----------------------------------------------------------
class DiscImage(object):
	"""Minimal read only UDF 2.50+ reader."""
	def __init__(self, stream):
		self.stream = stream
		self.metadata = None
		self.metadata_ref = None
		anchor = self._sectors(256)
		if len(anchor) < SECTOR or struct.unpack_from("<H", anchor)[0] != 2:
			raise RebuildError("Main file is not a UDF disc image")
		length, location = struct.unpack_from("<II", anchor, 16)
		metadata_lbn = None
		for i in range(length // SECTOR):
			desc = self._sectors(location + i)
			(tag,) = struct.unpack_from("<H", desc)
			if tag == 5:
				(self.start,) = struct.unpack_from("<I", desc, 188)
			elif tag == 6:
				self.file_set = struct.unpack_from("<IH", desc, 252)
				offset = 440
				for ref in range(struct.unpack_from("<I", desc, 268)[0]):
					pmap = desc[offset:offset + desc[offset + 1]]
					if b"*UDF Metadata Partition" in pmap:
						self.metadata_ref = ref
						(metadata_lbn,) = struct.unpack_from("<I", pmap, 40)
					offset += len(pmap)
			elif tag == 8:
				break
		if metadata_lbn is not None:
			entry = self._sectors(self.start + metadata_lbn)
			self.metadata = [(self.start + lbn, size) for size, lbn, _
			                 in self._allocations(entry, 0)]

	def _sectors(self, number, count=1):
		self.stream.seek(number * SECTOR)
		return self.stream.read(count * SECTOR)

	def _physical(self, lbn, partition):
		if self.metadata is not None and partition == self.metadata_ref:
			offset = lbn * SECTOR
			for start, size in self.metadata:
				if offset < size:
					return start + offset // SECTOR
				offset -= size
			raise RebuildError("Damaged disc image")
		return self.start + lbn

	def _allocations(self, entry, partition):
		(tag,) = struct.unpack_from("<H", entry)
		if tag not in (261, 266):
			raise RebuildError("Damaged disc image")
		base = 168 if tag == 261 else 208
		ea_size, ad_size = struct.unpack_from("<II", entry, base)
		offset = base + 8 + ea_size
		kind = entry[34] & 7
		if kind > 1:
			raise RebuildError("Unsupported disc image")
		step = 16 if kind else 8
		for pos in range(offset, offset + ad_size - step + 1, step):
			size, lbn = struct.unpack_from("<II", entry, pos)
			size &= 0x3FFFFFFF
			if not size:
				break
			if kind:
				(partition,) = struct.unpack_from("<H", entry, pos + 8)
			yield size, lbn, partition

	def _extents(self, lbn, partition):
		entry = self._sectors(self._physical(lbn, partition))
		return [(self._physical(l, p) * SECTOR, size) for size, l, p
		        in self._allocations(entry, partition)]

	def files(self):
		"""Returns {path: [(offset, size), ...]}"""
		result = {}
		root = self._sectors(self._physical(*self.file_set))
		todo = [("",) + struct.unpack_from("<IH", root, 404)]
		while todo:
			path, lbn, partition = todo.pop()
			data = b""
			for offset, size in self._extents(lbn, partition):
				self.stream.seek(offset)
				data += self.stream.read(size)
			pos = 0
			while (pos + 38 <= len(data) and
			       struct.unpack_from("<H", data, pos)[0] == 257):
				flags, name_size = data[pos + 18], data[pos + 19]
				icb = struct.unpack_from("<IH", data, pos + 24)
				start = pos + 38 + struct.unpack_from("<H", data, pos + 36)[0]
				raw = data[start:start + name_size]
				pos += (start - pos + name_size + 3) & ~3
				if flags & 8 or not raw:  # parent directory
					continue
				name = path + "/" + raw[1:].decode(
					"utf-16-be" if raw[0] == 16 else "latin-1")
				if flags & 2:
					todo.append((name,) + icb)
				else:
					result[name] = self._extents(*icb)
		return result

class MainStream(object):
	"""The transport stream (inside a disc image) the sample is made from."""
	def __init__(self, stream, extents, name):
		self.stream = stream
		self.extents = extents
		self.name = name
		self.size = sum(size for _, size in extents)

	def read(self, position, size):
		data = b""
		for offset, length in self.extents:
			if size <= 0:
				break
			if position >= length:
				position -= length
				continue
			self.stream.seek(offset + position)
			part = self.stream.read(min(size, length - position))
			data += part
			if len(part) < min(size, length - position):
				break
			size -= len(part)
			position = 0
		return data

	def clock_at(self, position):
		"""First PCR (90 kHz) from that position on."""
		position -= position % PACKET
		for _ in range(8):
			for _, pcr in clocks(self.read(position, PACKET * 32768)):
				return pcr
			position += PACKET * 32768
		return None

	def position_of(self, seconds):
		"""Position from where on the time is past the given seconds."""
		first = self.clock_at(0)
		if first is None:
			raise RebuildError("No clock found in the main stream")
		low, high = 0, self.size
		while high - low > 1 << 22:
			middle = (low + high) // 2
			clock = self.clock_at(middle)
			if clock is None or (clock - first) % 2 ** 33 > seconds * CLOCK:
				high = middle
			else:
				low = middle
		return min(self.size, high + (1 << 22)) // PACKET * PACKET

	def frame_times(self, pid, position):
		"""Yields the PTS of the video frames from that position on."""
		position -= position % PACKET
		while position < self.size:
			data = self.read(position, PACKET * 32768)
			for o in range(0, len(data) - PACKET + 1, PACKET):
				if (data[o + 6] != pid & 0xFF or
				    data[o + 5] & 0x5F != 0x40 | pid >> 8):
					continue  # other PID or no start of a frame
				start = o + 8
				if data[o + 7] & 0x20:
					start += 1 + data[o + 8]
				if data[start + 7:start + 8] >= b"\x80":
					yield read_pts(data, start + 9)
			position += PACKET * 32768

	def first_frame(self, pid, seconds):
		"""Time in 90 kHz ticks of the first frame in a cut that starts
		then: the first one in the stream that isn't shown earlier"""
		zero = next(self.frame_times(pid, 0))
		position = max(0, self.position_of(max(0, seconds - 3)) - (1 << 24))
		for pts in self.frame_times(pid, position):
			ticks = (pts - zero) % 2 ** 33
			if seconds * CLOCK - 1 <= ticks < 2 ** 32:
				return ticks
		return None

	def copy(self, path, end):
		"""Adds data to the file until it has the stream up to end."""
		with open(path, "ab") as out:
			position = out.tell()
			while position < end:
				data = self.read(position, min(1 << 24, end - position))
				if not data:
					raise RebuildError("Main file is incomplete")
				out.write(data)
				position += len(data)

def read_pts(data, pos):
	return ((data[pos] >> 1 & 7) << 30 | data[pos + 1] << 22 |
	        data[pos + 2] >> 1 << 15 | data[pos + 3] << 7 | data[pos + 4] >> 1)

def clocks(data):
	"""Yields (offset, PCR in 90 kHz) of the M2TS packets in the data"""
	for o in range(0, len(data) - PACKET + 1, PACKET):
		if data[o + 7] & 0x20 and data[o + 8] >= 7 and data[o + 9] & 0x10:
			yield o, int.from_bytes(data[o + 10:o + 14], "big") << 1 | (
				data[o + 14] >> 7)

def folder_files(folder):
	"""Returns {path in the disc: file} of an extracted disc image: the
	folder with the BDMV folder, or the BDMV folder itself"""
	folder = os.path.abspath(folder)
	if os.path.basename(folder).lower() == "bdmv":
		folder = os.path.dirname(folder)
	result = {}
	for name in ("STREAM", "CLIPINF", "PLAYLIST"):
		for root in [r for r in os.listdir(folder) if r.lower() == "bdmv"]:
			for sub in os.listdir(os.path.join(folder, root)):
				path = os.path.join(folder, root, sub)
				if sub.lower() == name.lower() and os.path.isdir(path):
					for f in os.listdir(path):
						result["/BDMV/%s/%s" % (name, f)] = os.path.join(
							path, f)
	return result

def open_main(path, wanted=None):
	"""Returns ([(MainStream, {pid: language})], [playlist start times]).
	A disc with episodes has more than one main stream."""
	def open_file(name):
		size = os.path.getsize(files[name])
		return MainStream(open(files[name], "rb"), [(0, size)], name)

	def open_extents(name):
		return MainStream(stream, files[name], name)

	def file_size(name):
		if open_name == open_file:
			return os.path.getsize(files[name])
		return sum(size for _, size in files[name])

	def read_file(name):
		main = open_name(name)
		try:
			return main.read(0, main.size)
		finally:
			if open_name == open_file:
				main.stream.close()

	folder = os.path.dirname(os.path.dirname(os.path.abspath(path)))
	if os.path.isdir(path):
		files, open_name = folder_files(path), open_file
	else:
		name = file_type_info(path).archived_file if is_rar(path) else ""
		stream = RarStream(path, name) if is_rar(path) else open(path, "rb")
		head = stream.read(PACKET * 3)
		if len(head) == PACKET * 3 and head[4::PACKET] == b"GGG":
			if os.path.basename(folder).lower() != "bdmv":
				size = stream.seek(0, 2) or stream.tell()
				return [(MainStream(stream, [(0, size)], path), {})], []
			# file of an extracted disc image
			stream.close()
			files, open_name = folder_files(folder), open_file
			wanted = os.path.basename(path)
		else:
			files, open_name = DiscImage(stream).files(), open_extents

	streams = [name for name in files
	           if name.lower().startswith("/bdmv/stream/") and
	           name.lower().endswith(".m2ts") and (wanted or "") in name]
	if not streams:
		raise RebuildError("No .m2ts file found in the main file")
	largest = max(file_size(name) for name in streams)
	main_streams = []
	for stream_name in sorted(streams):
		if file_size(stream_name) < largest * MIN_MAIN_SIZE:
			continue
		languages = {}
		info = "/BDMV/CLIPINF/%s.clpi" % stream_name.rsplit("/", 1)[1][:5]
		for name in files:
			if name.lower() == info.lower():
				languages = clip_languages(read_file(name))
		main_streams.append((open_name(stream_name), languages))
	start_times = set()
	for name in files:
		if re.match(r"(?i)/bdmv/playlist/[^/]*\.mpls$", name):
			start_times.add(playlist_start_time(read_file(name)))
	return main_streams, sorted(start_times - {0})

def playlist_start_time(mpls):
	"""IN_time of the first play item (45 kHz), 0 when there is none"""
	try:
		(pos,) = struct.unpack_from(">I", mpls, 8)
		if not struct.unpack_from(">H", mpls, pos + 6)[0]:
			return 0
		return struct.unpack_from(">I", mpls, pos + 10 + 14)[0]
	except struct.error:
		return 0

def clip_languages(clpi):
	"""{pid: language} from the ProgramInfo of a .clpi file"""
	languages = {}
	try:
		(pos,) = struct.unpack_from(">I", clpi, 12)
		programs = clpi[pos + 5]
		pos += 6
		for _ in range(programs):
			stream_count = clpi[pos + 6]
			pos += 8
			for _ in range(stream_count):
				(pid,) = struct.unpack_from(">H", clpi, pos)
				size = clpi[pos + 2]
				info = clpi[pos + 3:pos + 3 + size]
				pos += 3 + size
				if info[0] in (0x90, 0x91):  # graphics
					code = info[1:4]
				elif info[0] in (0x03, 0x04) or 0x80 <= info[0] <= 0xA2:
					code = info[2:5]  # audio and text
				else:
					continue
				if re.match(b"[a-z]{3}$", code):
					languages[pid] = code.decode("ascii")
	except (IndexError, struct.error):
		pass
	return languages

# tsMuxeR ---------------------------------------------------------------------
def is_muxer_name(name):
	"""tsMuxeR, tsmuxer-2.7.0, tsMuxeR.exe, but not the GUI or a log file"""
	name = re.sub(r"(?i)\.exe$", "", name)
	return bool(re.match(r"(?i)tsmuxer", name) and
	            not re.search(r"(?i)gui|\.[a-z]\w*$", name))

def is_ffmpeg_name(name):
	"""ffmpeg, ffmpeg.exe, ffmpeg-2.7"""
	return bool(re.match(r"(?i)ffmpeg(-?n?[\d.]+)?(\.exe)?$", name))

def find_executables(paths, is_name):
	"""Yields (absolute path, name to show)"""
	for path in paths:
		nested = []
		found = [path]
		if os.path.isdir(path):
			# the folder itself first: the subfolders of build_tsmuxer.sh
			# have the same executables again
			for root, folders, names in os.walk(path):
				folders.sort()
				found = sorted(os.path.join(root, name) for name in names
				               if is_name(name))
				if found and root == path:
					break
				if root != path:
					nested.extend(found)
			else:
				found = nested
		for exe in found:
			if not os.path.isfile(exe) or not os.access(exe, os.X_OK):
				continue
			# downloaded versions have the same name in different folders
			name = os.path.basename(exe)
			if exe in nested or not os.path.isdir(path):
				folder = os.path.basename(os.path.dirname(
					os.path.abspath(exe)))
				if re.match(r"(?i)(tsmuxer|ffmpeg)(\.exe)?$", name):
					name = folder + "/" + name
			yield os.path.abspath(exe), name

def usage_text(exe, *arguments):
	try:
		return run([exe] + list(arguments))
	except OSError as error:  # e.g. made for another system
		print("Skipping %s: %s" % (exe, error))
		return None

def find_muxers(paths):
	muxers = []
	for exe, name in find_executables(paths, is_muxer_name):
		usage = usage_text(exe)
		if usage is None:
			continue
		if "--no-hdmv-descriptor" in usage:
			option = ""  # default
		elif "--hdmv-descriptor" in usage:
			option = " --hdmv-descriptors"
		else:
			option = ""  # versions before the option always add them
		muxers.append(Muxer(exe, option, name))
	# used for most samples that aren't made with 2.6.15, which has another
	# output format
	return sorted(muxers, key=lambda m: not re.search(
		r"(?<![\d.])2\.7\.0(?!\.?\d)", m.name))

def find_ffmpegs(paths):
	return [Muxer(exe, "", name)
	        for exe, name in find_executables(paths, is_ffmpeg_name)
	        if "ffmpeg version" in (usage_text(exe, "-version") or "").lower()]

def run(command, folder=None):
	result = subprocess.run(command, stdout=subprocess.PIPE,
	                        stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
	                        cwd=folder)
	return result.stdout.decode("utf-8", "replace")

def parse_tracks(output):
	"""Tracks from the information tsMuxeR prints about a file."""
	tracks = []
	for block in re.split(r"(?m)^Track ID:", output)[1:]:
		codec = re.search(r"Stream ID:\s*(\S+)", block)
		if not codec:
			continue
		delay = re.search(r"Stream delay:\s*(-?\d+)", block)
		fps = re.search(r"Frame rate:\s*([\d.]+)", block)
		tracks.append(Track(int(block.split(None, 1)[0]), codec.group(1),
		                    int(delay.group(1)) if delay else 0,
		                    fps.group(1) if fps else ""))
	return tracks

def make_meta(settings, source, start, end, split=""):
	"""The settings file like tsMuxerGUI makes it. start, end: seconds
	split: option to split the output"""
	options = split or "--cut-start=%dms" % (start * 1000)
	if settings.start_time:
		options += " --start-time=%d" % settings.start_time
	lines = ["MUXOPT --no-pcr-on-video-pid --new-audio-pes%s --vbr "
	         "--vbv-len=500 %s --cut-end=%dms" % (
	         settings.muxer.hdmv_option, options, end * 1000)]
	video_fps = next(t.fps for t in settings.tracks if t.codec[0] == "V")
	for track in settings.tracks:
		parts = [track.codec, '"%s"' % source]
		if track.codec[0] == "V":
			if settings.fps:
				parts.append("fps=" + track.fps)
			if settings.sei and "AVC" in track.codec:
				parts.append(settings.sei)
		elif settings.timeshift and track.delay:
			parts.append("timeshift=%dms" % track.delay)
		if track.codec[0] == "S":
			parts.append("bottom-offset=24,font-border=2,text-align=center,"
			             "video-width=1920,video-height=1080,fps=" + video_fps)
		parts.append("track=%d" % track.pid)
		if settings.languages.get(track.pid):
			parts.append("lang=" + settings.languages[track.pid])
		lines.append(", ".join(parts))
	return "\n".join(lines) + "\n"

class Workspace(object):
	"""Runs tsMuxeR on the copied start of the main stream."""
	def __init__(self, main, folder):
		self.main = main
		self.folder = folder
		self.source = os.path.join(folder, "main.m2ts")
		self.runs = 0

	def clear(self):
		"""Makes room for the next main stream."""
		if os.path.exists(self.source):
			os.unlink(self.source)

	def need(self, seconds):
		end = self.main.position_of(seconds)
		have = (os.path.getsize(self.source)
		        if os.path.exists(self.source) else 0)
		if end > have:
			free = shutil.disk_usage(self.folder).free
			if end - have > free * 0.9:
				raise RebuildError("Not enough disk space: %d MB needed" %
				                   ((end - have) >> 20))
			self.main.copy(self.source, end)

	def _run(self, settings, start, end, split=""):
		self.need(end + MARGIN_SECONDS)
		self.runs += 1
		for name in os.listdir(self.folder):
			if name.startswith("sample."):
				os.unlink(os.path.join(self.folder, name))
		meta = os.path.join(self.folder, "sample.meta")
		out = os.path.join(self.folder, "sample.m2ts")
		# only file names: old versions can have problems with backslashes
		# and other characters in the path of the folder
		with open(meta, "w", encoding="utf-8", newline="\n") as f:
			f.write(make_meta(settings, os.path.basename(self.source), start,
			                  end, split))
		run([settings.muxer.path, os.path.basename(meta),
		     os.path.basename(out)], self.folder)
		return out

	def mux(self, settings, start, end):
		out = self._run(settings, start, end)
		return out if os.path.exists(out) else None

	def split(self, settings, option, end):
		"""Splits the main file up to end, returns the files."""
		size = self.main.position_of(end)
		if size > shutil.disk_usage(self.folder).free * 0.9:
			raise RebuildError("Not enough disk space: %d MB needed" %
			                   (size >> 20))
		self._run(settings, 0, end, option)
		return [os.path.join(self.folder, name)
		        for name in sorted(os.listdir(self.folder))
		        if re.match(r"sample\.split\.\d+\.m2ts$", name)]

# search ----------------------------------------------------------------------
def time_step(head):
	"""Arrival time difference of the first two packets"""
	return (struct.unpack_from(">I", head, PACKET)[0] -
	        struct.unpack_from(">I", head)[0]) % ATS_WRAP

def first_clock(head, pts_offset, distance=FIRST_PCR_DISTANCE):
	"""27 MHz time in the main file of the first PCR, modulo ATS_WRAP"""
	(ats,) = struct.unpack_from(">I", head)
	clock = (ats & (ATS_WRAP - 1)) + distance
	return (clock - (pts_offset - VBV) * 300) % ATS_WRAP

def find_pts_offset(head):
	"""Time stamp a version starts with, from a cut without cut start"""
	limit = 2 * CLOCK * 300
	for offset in PTS_OFFSETS:
		# just before the start when an audio track has a negative delay
		if (first_clock(head, offset) + limit) % ATS_WRAP < 2 * limit:
			return offset
	return None

def format_bytes(head):
	"""Without the time stamps and continuity counters: these depend on the
	cut start and on the previous parts of a split"""
	result = bytearray(head)
	for packet in range(0, len(result), PACKET):
		result[packet:packet + 4] = b"\x00" * 4
		result[packet + 7] &= 0xF0
	return bytes(result)

def same_format(head, signature):
	return (len(head) >= len(signature) and
	        format_bytes(head[:len(signature)]) == format_bytes(signature))

def frame_error(ticks, fps):
	"""Distance in 90 kHz ticks to the time of the nearest video frame"""
	fps = {"23.976": 24000 / 1001., "29.97": 30000 / 1001.,
	       "59.94": 60000 / 1001.}.get(fps, float(fps))
	frame = CLOCK / fps
	return abs(ticks - round(ticks / frame) * frame)

def start_behaviour(workspace, settings, pts_offset):
	"""Finds out what a version starts with, from cuts early in the main
	file."""
	fps = next(t.fps for t in settings.tracks if t.codec[0] == "V")
	workspace.need(max(CALIBRATION_STARTS) + TEST_SECONDS + MARGIN_SECONDS)
	behaviour = FRAME_AFTER
	for start in CALIBRATION_STARTS:
		head = test_cut(workspace, settings, start)
		if not head:
			continue
		ticks = first_clock(head, pts_offset) / 300.
		if frame_error(ticks, fps) > 5:
			return AUDIO_AFTER
		if ticks < start * CLOCK - 5:
			behaviour = FRAME_BEFORE
	return behaviour

def cut_starts(signature, fps, duration, pts_offset, behaviour=FRAME_AFTER,
               whole_ticks=False):
	"""Possible cut starts, most likely first.

	The 30 bit arrival time stamp only has the time of the first PCR modulo
	39.8 seconds. Few of these times are also the time of a frame, or just
	after a whole second for audio frames.
	whole_ticks: the time must be a whole number of 90 kHz ticks"""
	result = {}
	distance = FIRST_PCR_DISTANCE
	if behaviour == SPLIT_PART:
		distance = 3 * time_step(signature)
	base = first_clock(signature, pts_offset, distance)
	while base < duration * CLOCK * 300:
		ticks = base / 300.
		whole = base % 300 == 0
		base += ATS_WRAP
		if whole_ticks and not whole:
			continue
		seconds = ticks / CLOCK
		whole = int(floor(seconds + 0.0001))
		fraction = max(0., seconds - whole)
		if behaviour == AUDIO_AFTER:
			if fraction > MAX_AUDIO_FRAME:
				continue
			options = [(whole, fraction)]
		# frame durations are rounded: they drift a bit over time
		elif frame_error(ticks, fps) > 2 + seconds * 0.0015:
			continue
		elif behaviour == FRAME_BEFORE:
			before = int(ceil(seconds - 0.0001))
			options = [(before + i, before - seconds) for i in range(3)]
		elif behaviour == SPLIT_PART:
			options = [(seconds, 0)]  # any key frame
		else:
			# frames before the first one in display order can be dropped:
			# the cut can be some frames earlier
			options = [(whole, fraction), (whole - 1, fraction)]
		for number, (start, fraction) in enumerate(options):
			if start >= 0:
				result.setdefault(start, CutStart(start, number, fraction))
	return sorted(result.values(), key=lambda s: s[1:] + s[:1])

def parse_pmt(packets):
	"""Returns (section length, [bytes of each stream entry])"""
	packet = packets[PACKET + 4:PACKET * 2]
	section = packet[5:]
	length = struct.unpack_from(">H", section, 1)[0] & 0xFFF
	pos = 12 + (struct.unpack_from(">H", section, 10)[0] & 0xFFF)
	end = min(3 + length - 4, len(section))
	entries = []
	while pos + 5 <= end:
		size = 5 + (struct.unpack_from(">H", section, pos + 3)[0] & 0xFFF)
		entries.append(section[pos:pos + size])
		pos += size
	return length, entries

def track_subsets(start_bytes, signature, tracks):
	"""Track selections that have the PMT size of the sample. start_bytes:
	start of a cut with all tracks"""
	if len(signature) < PACKET + 12:
		return
	wanted = struct.unpack_from(">H", signature, PACKET + 10)[0] & 0xFFF
	length, entries = parse_pmt(start_bytes)
	if len(entries) != len(tracks) or length <= wanted:
		return
	surplus = length - wanted
	optional = [i for i, t in enumerate(tracks) if t.codec[0] != "V"]
	for count in range(1, len(optional) + 1):
		for removed in itertools.combinations(optional, count):
			if sum(len(entries[i]) for i in removed) == surplus:
				yield [t for i, t in enumerate(tracks) if i not in removed]

def file_crc(path):
	crc = 0
	with open(path, "rb") as f:
		for data in iter(lambda: f.read(1 << 22), b""):
			crc = crc32(data, crc)
	return crc & 0xFFFFFFFF

def overflow_start(times):
	"""times: arrival time stamps at the end of a file. Returns the index of
	the first one that a 32-bit tsMuxeR writes as 0, None when there is none.

	When the clock at the end of a split part is before the previous one, the
	negative difference is used as an unsigned 64-bit number. It is divided
	over the last packets, so the time goes up to 2 ** 64. 64-bit versions
	write the low bits, but the conversion in 32-bit versions is signed: from
	2 ** 63 on the low bits are 0."""
	steps = [(b - a) % ATS_WRAP for a, b in zip(times, times[1:])]
	first = next((i for i, step in enumerate(steps, 1)
	              if step > MAX_TIME_STEP), None)
	# all steps to the end must be the same, except for rounding
	if first is None or any(
			4096 < (step - steps[first]) % ATS_WRAP < ATS_WRAP - 4096
			for step in steps[first:-1]):
		return None
	count = len(times) - first
	return first + (count + 1) // 2 - 1 if count > 3 else None

def overflow_times(path):
	"""Changes the time stamps to what a 32-bit tsMuxeR writes. Returns
	whether the file changed."""
	with open(path, "r+b") as f:
		size = f.seek(0, 2)
		start = max(0, size // PACKET - OVERFLOW_PACKETS) * PACKET
		f.seek(start)
		data = bytearray(f.read())
		times = [struct.unpack_from(">I", data, o)[0] & (ATS_WRAP - 1)
		         for o in range(0, len(data) - PACKET + 1, PACKET)]
		first = overflow_start(times)
		if first is None:
			return False
		for o in range(first * PACKET, len(data) - PACKET + 1, PACKET):
			data[o:o + 4] = b"\x00" * 4
		f.seek(start)
		f.write(data)
	return True

def matching_crc(path, srs_data):
	"""CRC32 of the file. The time stamps in the file are changed to the ones
	of a 32-bit tsMuxeR when it doesn't match."""
	crc = file_crc(path)
	if crc != srs_data.crc32 and overflow_times(path):
		return file_crc(path)
	return crc

def last_time(path, size):
	"""Seconds since the start of the file when it has this size."""
	first = last = None
	with open(path, "rb") as f:
		for _, first in clocks(f.read(PACKET * 1000)):
			break
		f.seek(max(0, size - PACKET * 20000) // PACKET * PACKET)
		for _, last in clocks(f.read(min(size, PACKET * 20000))):
			pass
	if first is None or last is None:
		return 0
	return ((last - first) % 2 ** 33) / float(CLOCK)

def find_ends(workspace, settings, start, size, limit):
	"""Cut ends in seconds that give the right size, or close to it."""
	seconds = 90
	while True:
		out = workspace.mux(settings, start, min(start + seconds, limit))
		if not out:
			return []
		if os.path.getsize(out) > size or start + seconds >= limit:
			break
		seconds *= 2
	middle = start + last_time(out, size)
	# the last clock is written at most about a second before the cut end
	guesses = sorted(range(max(start + 1, int(middle) - 1), int(middle) + 4),
	                 key=lambda s: abs(s - middle - 0.5))
	guesses.sort(key=lambda s: (s - start) % 5 != 0)  # e.g. 60 seconds
	return guesses

def test_cut(workspace, settings, start):
	out = workspace.mux(settings, start, start + TEST_SECONDS)
	if not out:
		return b""
	with open(out, "rb") as f:
		return f.read(PACKET * 2)

def matching_formats(signature, workspace, muxer, tracks, languages):
	"""Settings of a version that give the first 256 bytes of the sample,
	except for the time stamps.
	Returns a list of Formats."""
	result = []
	for langs in ([languages, {}] if languages else [{}]):
		selections = [tracks]
		for selection in selections:  # grows with the first one
			settings = Settings(muxer, selection, langs, True,
			                    "insertSEI, contSPS", True)
			head = test_cut(workspace, settings, 0)
			if len(head) < PACKET * 2:
				continue
			if not same_format(head, signature[:PACKET]):
				return result  # the PAT only depends on the version
			if same_format(head, signature):
				offset = find_pts_offset(head)
				if offset is not None:
					result.append(Format(
						settings, offset, time_step(head),
						first_clock(head, offset) % 300 == 0))
			elif selection is tracks:
				selections.extend(itertools.islice(
					track_subsets(head, signature, tracks), 32))
	return result

def attempt_order(attempt):
	"""Most reliable first, then the ones that need the least data. The time
	of an audio frame says little: more wrong cut starts are possible."""
	start, number, _, behaviour = attempt
	return (start.option, behaviour == AUDIO_AFTER, start.seconds, number)

class StreamSearch(object):
	"""What is possible for one main stream"""
	def __init__(self, workspace, languages, log):
		self.workspace = workspace
		self.languages = languages
		self.log = log
		self.duration = 0
		self.attempts = []
		self.normal = []  # formats that can have a custom start time
		self.ends = {}  # cut start -> cut ends, best guess first

def search(srs_data, signature, searches, muxers, start_times, log):
	"""searches: a StreamSearch for each main stream"""
	for current in searches:
		find_attempts(signature, current, muxers)
		if len(searches) > 1:
			current.workspace.clear()

	def first_attempts(current):
		return [a for a in current.attempts
		        if a[:2] == current.attempts[0][:2]]

	def other_attempts(current):
		return [a for a in current.attempts
		        if a[:2] != current.attempts[0][:2]]

	def skipped_attempts(current):
		# the quick pass tries everything for a split
		return [a for a in first_attempts(current) if a[3] != SPLIT_PART]

	# 3) and 4) the most likely version and cut start for all main streams
	# first: other settings and versions often give the same wrong size
	passes = [(first_attempts, False), (other_attempts, False)]
	if len(searches) > 1:
		passes[:1] = [(first_attempts, True), (skipped_attempts, False)]
	for choose, quick in passes:
		for current in searches:
			found = try_attempts(srs_data, signature, current, choose(current),
			                     quick)
			if found:
				return found
			if len(searches) > 1:
				current.workspace.clear()

	for current in searches:
		found = try_custom_starts(srs_data, signature, current, start_times)
		if found:
			return found
		if len(searches) > 1:
			current.workspace.clear()
	return None

def find_attempts(signature, current, muxers):
	workspace, log = current.workspace, current.log
	attempts, normal = current.attempts, current.normal
	workspace.need(MARGIN_SECONDS)
	first = workspace.main.clock_at(0)
	last = workspace.main.clock_at(
		max(0, workspace.main.size - PACKET * 32768))
	if first is None or last is None:
		raise RebuildError("No clock found in the main stream")
	duration = ((last - first) % 2 ** 33) / float(CLOCK) + 1
	current.duration = duration

	# 1) versions, tracks and languages: only needs the start of the main file
	for number, muxer in enumerate(muxers):
		name = muxer.name
		tracks = parse_tracks(run(
			[muxer.path, os.path.basename(workspace.source)],
			workspace.folder))
		video = [t for t in tracks if t.codec[0] == "V"]
		if not video or not video[0].fps:
			log("%s: main stream not supported" % name)
			continue
		formats = matching_formats(signature, workspace, muxer, tracks,
		                           current.languages)
		if not formats:
			log("%s: other output format" % name)
			continue
		# 2) cut starts
		starts = []
		for found in formats:
			whole_ticks = found.whole_ticks
			if found.step != time_step(signature):
				behaviour, whole_ticks = SPLIT_PART, False
			else:
				behaviour = start_behaviour(workspace, found.settings,
				                            found.pts_offset)
			starts = cut_starts(signature, video[0].fps, duration,
			                    found.pts_offset, behaviour, whole_ticks)
			for start in starts:
				attempts.append((start, number, found.settings, behaviour))
			if behaviour == FRAME_AFTER and whole_ticks:
				normal.append(found)
		log("%s: possible, %s: %s" % (
			name, "split part starts" if behaviour == SPLIT_PART
			else "cut starts", ", ".join(clock_text(s.seconds) for s in starts) or "none"))

	attempts.sort(key=attempt_order)

def try_attempts(srs_data, signature, current, attempts, quick=False):
	for start, _, settings, behaviour in attempts:
		if behaviour == SPLIT_PART:
			found = try_split(srs_data, signature, current.workspace, settings,
			                  start.seconds, current.log)
		else:
			found = try_cut(srs_data, signature, current.workspace, settings,
			                start.seconds, int(ceil(current.duration)),
			                current.ends, current.log, quick)
		if found:
			return found
	return None

def try_custom_starts(srs_data, signature, current, start_times):
	log = current.log
	if current.normal:
		log("trying custom start times")
	video = [t for f in current.normal for t in f.settings.tracks
	         if t.codec[0] == "V"]
	for start, start_time in custom_starts(
			signature, current.workspace.main, video, current.duration,
			start_times):
		log("possible: cut start %s with start time %d (%s)" % (
			clock_text(start), start_time,
			clock_text(start_time / START_TIME_CLOCK)))
		for found in current.normal:
			result = try_cut(
				srs_data, signature, current.workspace,
				found.settings._replace(start_time=start_time), start,
				int(ceil(current.duration)), current.ends, log)
			if result:
				return result
	return None

def shifted_starts(signature, fps, duration, start_times):
	"""Returns [(..., cut start, start time, ticks)], most likely first, with
	ticks a time of a frame just after the cut start.
	start_times: the ones that are tried in addition to whole seconds"""
	# the arrival time stamp in whole ticks, modulo 2 ** 28
	base = first_clock(signature, 0)
	wrap = ATS_WRAP // 4
	clock = next((c // 300 % wrap for c in
	              range(base, base + 75 * ATS_WRAP, ATS_WRAP)
	              if c % 300 == 0), None)
	if clock is None:
		return []
	result = []
	seconds = range(START_TIME_CLOCK, MAX_START_TIME, START_TIME_CLOCK)
	for value in itertools.chain(start_times, seconds):
		if value * 2 in PTS_OFFSETS:
			continue
		for ticks in range((clock - value * 2) % wrap, int(duration * CLOCK),
		                   wrap):
			start = (ticks + 1) // CLOCK
			if (ticks - start * CLOCK < MAX_FIRST_FRAME * CLOCK and
			    frame_error(ticks, fps) <= 2 + start * 0.0015):
				result.append((value not in start_times, start % 60 != 0,
				               start % 10 != 0, start, value, ticks))
	return sorted(set(result))

def custom_starts(signature, main_stream, video, duration, start_times):
	"""Yields the shifted starts where the main file has a first frame."""
	if not video:
		return
	first_frames = {}
	for option in shifted_starts(signature, video[0].fps, duration,
	                             start_times):
		start, start_time, ticks = option[3:]
		if start not in first_frames:
			first_frames[start] = main_stream.first_frame(video[0].pid, start)
		frame = first_frames[start]
		if frame is not None and abs(frame - ticks) <= 3 + start * 0.0015:
			yield start, start_time

def variants(settings):
	"""Setting combinations that can't be seen in the first 256 bytes,
	grouped by the ones that often don't change anything"""
	delayed = any(t.delay for t in settings.tracks if t.codec[0] != "V")
	avc = any("AVC" in t.codec for t in settings.tracks)
	for fps in (True, False):
		yield [settings._replace(fps=fps, timeshift=timeshift, sei=sei)
		       for timeshift in ((True, False) if delayed else (True,))
		       for sei in (("insertSEI, contSPS", "", "insertSEI", "contSPS",
		                    "forceSEI, contSPS") if avc else ("",))]

def try_cut(srs_data, signature, workspace, settings, start, limit, ends,
            log, quick=False):
	"""quick: only try the other settings when the first ones give the right
	size"""
	name = settings.muxer.name
	results = set()
	for group in variants(settings):
		head = test_cut(workspace, group[0], start)
		if head[:len(signature)] != signature:
			continue
		if start not in ends:
			ends[start] = find_ends(workspace, group[0], start,
			                        srs_data.size, limit)
		for number, variant in enumerate(group):
			sizes = []
			for end in ends[start]:
				out = workspace.mux(variant, start, end)
				if not out:
					continue
				size = os.path.getsize(out)
				crc = (matching_crc(out, srs_data)
				       if size == srs_data.size else None)
				sizes.append((abs(size - srs_data.size), end, size, crc))
				if crc == srs_data.crc32:
					log("%s: %s" % (name, describe(variant, start, end)))
					return out
				if crc is not None:
					break
			if not sizes:
				continue
			_, end, size, crc = min(sizes, key=lambda s: s[0])
			log("%s: %s: %d bytes%s" % (name, describe(variant, start, end),
				size, "" if crc is None else " CRC %08X" % crc))
			# only the other settings can be wrong now
			ends[start].sort(key=lambda e: e != end)
			if number == 0 and (size, crc) in results:
				break  # same output as the other group
			results.add((size, crc))
			if quick and crc is None:
				return None
			if number == 0:
				group_ends = ends[start]
				ends[start] = group_ends[:1] if crc is not None else (
					group_ends[:2])
	if not results:
		log("%s: %s: no match" % (name, clock_text(start)))
	return None

def split_options(start, length, size):
	"""Split settings that can have a part that starts at that time, most
	likely first. length: about the duration of the sample in seconds"""
	durations = []
	for duration in range(5, int(length * 1.5) + 2):
		# each part ends at the first key frame after the duration
		parts = int(start // duration)
		if any(start <= count * (duration + 2)
		       for count in range(max(1, parts // 2), parts + 1)):
			durations.append(duration)
	durations.sort(key=lambda d: (d != 60, d % 30 != 0, d % 10 != 0,
	                              d % 5 != 0, abs(d - length)))
	sizes = []
	for unit, factor in (("MB", 1000 ** 2), ("MiB", 1024 ** 2)):
		# a part is a bit larger than the limit
		for value in range(size // factor, int(size / 1.15 / factor), -1):
			if value % 10 == 0:
				sizes.append((value % 100 != 0, value % 50 != 0, value, unit))
	options = ["--split-duration=%ds" % d for d in durations]
	size_options = ["--split-size=%d%s" % s[2:] for s in sorted(sizes)]
	# the default of the GUI, round sizes and then the less likely ones
	half = MAX_SPLIT_OPTIONS // 2
	return options[:half] + size_options[:half]

def try_split(srs_data, signature, workspace, settings, start, log):
	name = settings.muxer.name
	minute = (workspace.main.position_of(start + 60) -
	          workspace.main.position_of(start)) or 1
	# tracks that are not in the sample make it longer
	length = 60. * srs_data.size / minute
	options = split_options(start, length, srs_data.size)
	end = int(start + length * 1.5 + 30)
	crc = None
	matched = []  # options that have a part with the right start
	for group in variants(settings):
		for number, variant in enumerate(group):
			if number and not matched:
				break
			for option in matched[:1] or options:
				for part in workspace.split(variant, option, end):
					with open(part, "rb") as f:
						if f.read(len(signature)) != signature:
							continue
					size = os.path.getsize(part)
					crc = (matching_crc(part, srs_data)
					       if size == srs_data.size else None)
					text = "%s: part %s with %s (%s)" % (
						name, part.split(".")[-2], option,
						describe_options(variant))
					if crc == srs_data.crc32:
						log(text)
						return part
					log("%s: %d bytes%s" % (text, size,
						"" if crc is None else " CRC %08X" % crc))
					# the best one is used for the other variants
					if option not in matched:
						matched.insert(0 if crc is not None else
						               len(matched), option)
				if matched and matched[0] == option and crc is not None:
					break
	if not matched:
		log("%s: no split part starts at %s" % (name, clock_text(start)))
	return None

# FFmpeg ----------------------------------------------------------------------
def is_ffmpeg_sample(signature):
	"""The first packet has the names FFmpeg gives to the service."""
	return (len(signature) >= PACKET and signature[4:7] == b"\x47\x40\x11" and
	        b"FFmpeg" in signature[:PACKET])

class Timeline(object):
	"""Positions in the main stream for each time, without reading it all"""
	def __init__(self, main):
		self.points = [(0., 0)]  # seconds, position
		self.packets = Counter()  # (high byte with flags, low byte) of the PID
		first = main.clock_at(0)
		position = TIMELINE_STEP
		while first is not None and position < main.size:
			position -= position % PACKET
			data = main.read(position, PACKET * 2048)
			self.packets.update(zip(data[5::PACKET], data[6::PACKET]))
			for offset, pcr in clocks(data):
				seconds = ((pcr - first) % 2 ** 33) / float(CLOCK)
				if self.points[-1][0] < seconds < 2 ** 32 / CLOCK:
					self.points.append((seconds, position + offset))
				break
			position += TIMELINE_STEP
		self.duration = self.points[-1][0]

	def position(self, seconds):
		return self._interpolate(seconds, 0)

	def _interpolate(self, value, column):
		points = self.points
		low, high = 0, len(points) - 1
		if high == 0 or value >= points[high][column]:
			return points[high][1 - column]
		while high - low > 1:
			middle = (low + high) // 2
			if points[middle][column] <= value:
				low = middle
			else:
				high = middle
		a, b = points[low], points[high]
		part = (value - a[column]) / float(b[column] - a[column])
		return a[1 - column] + part * (b[1 - column] - a[1 - column])

	def other_rate(self, pids):
		"""Bytes each second of everything but these tracks"""
		other = sum(count for (high, low), count in self.packets.items()
		            if (high & 0x1F) << 8 | low not in pids)
		return (float(other) / (sum(self.packets.values()) or 1) *
		        self.points[-1][1] / (self.duration or 1))

	def size(self, start, length, other_rate):
		return (self.position(start + length) - self.position(start) -
		        other_rate * length)

	def length(self, start, size, other_rate):
		"""Seconds from the start that give that size, None if there is not
		enough left."""
		low, high = 0., self.duration - start
		if self.size(start, high, other_rate) < size:
			return None
		while high - low > 0.05:
			middle = (low + high) / 2
			if self.size(start, middle, other_rate) < size:
				low = middle
			else:
				high = middle
		return high

def ffmpeg_cuts(timeline, size, other_rate):
	"""Returns [(cost, cut start, estimated length)], the most round and best
	fitting cuts first."""
	cuts = []
	for start in range(0, int(timeline.duration), 5):
		length = timeline.length(start, size, other_rate)
		if length is None or length < 1:
			continue
		cost = next(c for c, step in enumerate((60, 30, 10, 5))
		            if start % step == 0)
		# how much the size of a cut with a round length differs
		length_cost, error, longest = 3, 0, length
		for number, step in enumerate((60, 30, 10)):
			whole = max(1, int(round(length / step))) * step
			error = abs(timeline.size(start, whole, other_rate) / size - 1)
			if error <= MAX_ESTIMATE_ERROR:
				length_cost, longest = number, max(length, whole)
				break
		cuts.append((cost + length_cost, error, start, longest))
	return [(cost, start, length)
	        for cost, _, start, length in sorted(cuts)]

def output_pids(head):
	"""Returns (PID of the PMT, PID of the first track) of an FFmpeg sample:
	these depend on the version."""
	pmt = None
	for o in range(0, len(head) - PACKET + 1, PACKET):
		pid = (head[o + 5] & 0x1F) << 8 | head[o + 6]
		if pid == 0 and pmt is None:
			pmt = (head[o + 19] & 0x1F) << 8 | head[o + 20]
		elif pid == pmt:
			entries = parse_pmt(b"\x00" * PACKET + head[o:o + PACKET])[1]
			if entries:
				return pmt, (entries[0][1] & 0x1F) << 8 | entries[0][2]
	return pmt, None

def sample_packets(path):
	"""Yields (position, data) of the file"""
	position = 0
	with open(path, "rb") as f:
		for data in iter(lambda: f.read(PACKET * 32768), b""):
			yield position, data
			position += len(data)

def track_size(path):
	"""Size of the packets with tracks: without the tables FFmpeg repeats"""
	packets = Counter()
	pmt = None
	for position, data in sample_packets(path):
		if position == 0:
			pmt = output_pids(data[:PACKET * 64])[0]
		packets.update(zip(data[5::PACKET], data[6::PACKET]))
	return PACKET * sum(count for (high, low), count in packets.items()
	                    if 0x1F < (high & 0x1F) << 8 | low < 0x1FFF and
	                    (high & 0x1F) << 8 | low != pmt)

def last_video_time(path, video, end):
	"""DTS of the last video frame that starts before that position"""
	high, low = 0x40 | video >> 8, video & 0xFF
	window = PACKET * 8192
	with open(path, "rb") as f:
		while end > 0:
			begin = max(0, end - window)
			f.seek(begin)
			data = f.read(end - begin)
			for o in range(len(data) - PACKET, -1, -PACKET):
				if data[o + 6] != low or data[o + 5] & 0x5F != high:
					continue  # other track or not the start of a frame
				start = o + 8
				if data[o + 7] & 0x20:
					start += 1 + data[o + 8]
				flags = data[start + 7] >> 6
				if flags >= 2:
					return read_pts(data, start + (14 if flags == 3 else 9))
			end = begin
	return None

def exact_length(path, length, size):
	"""Length of the cut that has the wanted size, None when the file is too
	small. path: a cut with the given length"""
	end = os.path.getsize(path)
	if end < size:
		return None
	with open(path, "rb") as f:
		video = output_pids(f.read(PACKET * 64))[1]
	if video is None:
		return None
	last = last_video_time(path, video, end)
	at_size = last_video_time(path, video, size)
	if last is None or at_size is None:
		return None
	return length - (last - at_size) % 2 ** 33 / float(CLOCK)

class FFmpegWorkspace(object):
	"""Runs FFmpeg on the start of the main stream followed by the part with
	the cut. The times count from the start of the used tracks, so FFmpeg needs
	the start too. It must not correct the jump in time after it."""
	def __init__(self, workspace, timeline):
		self.workspace = workspace
		self.main = workspace.main
		self.folder = workspace.folder
		self.head = os.path.getsize(workspace.source)
		self.source = workspace.source
		self.timeline = timeline
		self.part = None

	def need(self, start, end):
		begin = int(self.timeline.position(max(0, start - LEAD_SECONDS)))
		stop = min(self.main.size, int(self.timeline.position(end + 5)) +
		           TIMELINE_STEP)
		begin = max(self.head, begin - begin % (PACKET * 32))
		if self.part and self.part[0] == begin and self.part[1] >= stop:
			return
		if stop - begin > shutil.disk_usage(self.folder).free * 0.9:
			raise RebuildError("Not enough disk space: %d MB needed" %
			                   ((stop - begin) >> 20))
		self.part = None
		with open(self.source, "r+b") as f:
			f.truncate(self.head)
			f.seek(self.head)
			position = begin
			while position < stop:
				data = self.main.read(position, min(1 << 24, stop - position))
				if not data:
					raise RebuildError("Main file is incomplete")
				f.write(data)
				position += len(data)
		self.part = begin, stop

	def cut(self, ffmpeg, tracks, seek_first, start, length):
		"""Returns the path of the sample or None."""
		self.need(start, start + length)
		self.workspace.runs += 1
		out = os.path.join(self.folder, "sample.m2ts")
		if os.path.exists(out):
			os.unlink(out)
		seek = ["-ss", str(start)] if start else []
		source = ["-i", os.path.basename(self.source)]
		if not seek_first:
			# reads over the jump. This changes the end of the cut in some
			# versions when it is used with the seek option first.
			source = ["-dts_delta_threshold", "1000000"] + source
		run([ffmpeg.path, "-v", "quiet", "-y"] +
		    (seek + source if seek_first else source + seek) +
		    ["-t", str(length)] + list(tracks) +
		    ["-c", "copy", os.path.basename(out)], self.folder)
		return out if os.path.exists(out) else None

def main_tracks(head):
	"""Returns (PIDs of the video, audio and other tracks) in their order in
	the start of the main file."""
	video, audio, other = [], [], []
	for o in range(0, len(head) - PACKET + 1, PACKET):
		if head[o + 5:o + 7] == b"\x41\x00":  # PMT of a Blu-ray disc
			for entry in parse_pmt(b"\x00" * PACKET + head[o:o + PACKET])[1]:
				kind = (video if entry[0] in (0x02, 0x1B, 0x20, 0x24, 0xEA)
				        else other if entry[0] in (0x90, 0x91, 0x92)
				        else audio)
				kind.append((entry[1] & 0x1F) << 8 | entry[2])
			break
	return video, audio, other

def ffmpeg_track_options(video, audio, other):
	"""Yields (options, PIDs of these tracks). The default is the last one:
	its audio track is the one that gives the same size."""
	first = ("-map", "0:v:0")
	if len(video) > 1 or other:
		yield ("-map", "0"), video + audio + other
	if len(audio) > 1:
		yield first + ("-map", "0:a"), video[:1] + audio
	for number, pid in enumerate(audio):
		yield first + ("-map", "0:a:%d" % number), video[:1] + [pid]
	yield first, video[:1]
	yield (), video[:1] + audio[:1]

def ffmpeg_tracks(runner, ffmpeg):
	"""Returns [(options, PIDs)], most likely first and without the ones that
	are the same as the default."""
	found = {}
	order = []
	for options, pids in ffmpeg_track_options(*main_tracks(
			runner.main.read(0, PACKET * 64))):
		out = runner.cut(ffmpeg, options, False, 0, CALIBRATION_SECONDS)
		size = track_size(out) if out else 0
		if not size:
			continue
		if options or size not in found:
			order.append(size)
			found.setdefault(size, (options, pids))
		else:
			found[size] = options, found[size][1]
			order.append(size)
	# the default first
	order = order[-1:] + order[:-1]
	return [found[size] for number, size in enumerate(order)
	        if size not in order[:number]]

def ffmpeg_command(ffmpeg, tracks, seek_first, start, length):
	return "%s %s -t %s %s-c copy" % (
		ffmpeg.name, ("-ss %s -i INPUT" if seek_first else "-i INPUT -ss %s") %
		clock_text(start), length, "".join(t + " " for t in tracks))

def search_ffmpeg(srs_data, signature, searches, ffmpegs, log):
	"""searches: a StreamSearch for each main stream"""
	cuts = []
	for index, current in enumerate(searches):
		current.workspace.need(MARGIN_SECONDS)
		runner = FFmpegWorkspace(current.workspace,
		                         Timeline(current.workspace.main))
		cuts.extend((cost, number, index, runner, cut)
		            for cost, number, cut in find_ffmpeg_cuts(
		            	srs_data, signature, runner, ffmpegs, current.log))
	if cuts:
		log("%d cuts to try" % len(cuts))
	cuts.sort(key=lambda c: c[:3])

	# 3) the exact length must be a whole number of seconds
	for count, (_, _, index, runner, cut) in enumerate(cuts, 1):
		start, estimate, tracks, group = cut
		if count % 50 == 0:
			log("%d cuts tried" % count)
		# with the option before the input there is more audio at the start
		for seek_first in ((False, True) if start else (False,)):
			length = whole_length(runner, group[0], tracks, seek_first,
			                      start, estimate, srs_data.size)
			if length is None:
				continue
			found = try_ffmpeg_cut(srs_data, runner, group, (
				tracks, seek_first, start, length), searches[index].log)
			if found:
				return found
	return None

def find_ffmpeg_cuts(srs_data, signature, runner, ffmpegs, log):
	"""Returns [(cost, track option number, (cut start, estimated length,
	track options, versions))]"""
	# 1) versions
	possible = []
	for ffmpeg in ffmpegs:
		out = runner.cut(ffmpeg, (), False, 0, CALIBRATION_SECONDS)
		head = b""
		if out:
			with open(out, "rb") as f:
				head = f.read(len(signature))
		same = same_format(head, signature)
		log("%s: %s" % (ffmpeg.name, "possible" if same else
			"other output format" if head else "main stream not supported"))
		if same:
			possible.append(ffmpeg)
	if not possible:
		return []

	# 2) cuts that can have the sample size with each choice of tracks
	cuts = []
	for number, (tracks, pids) in enumerate(
			ffmpeg_tracks(runner, possible[-1])):
		for group, part in size_groups(runner, possible, tracks):
			cuts.extend((number + cost, number, (start, length, tracks, group))
			            for cost, start, length in ffmpeg_cuts(
			            	runner.timeline, srs_data.size * part,
			            	runner.timeline.other_rate(pids)))
	return cuts

def size_groups(runner, ffmpegs, tracks):
	"""Returns [([versions with about the same output size], part of the output
	that is tracks)]. The newest version first: the oldest ones can't copy
	subtitles and make larger files with some audio."""
	groups = []
	for ffmpeg in reversed(ffmpegs):
		out = runner.cut(ffmpeg, tracks, False, 0, CALIBRATION_SECONDS)
		size = os.path.getsize(out) if out else 0
		if not size:
			continue
		for group in groups:
			if abs(group[0] - size) < size * MAX_SIZE_DIFFERENCE:
				group[1].append(ffmpeg)
				break
		else:
			groups.append((size, [ffmpeg], float(track_size(out)) / size))
	return [group[1:] for group in groups]

def whole_length(runner, ffmpeg, tracks, seek_first, start, estimate, wanted):
	"""Length of the cut with the wanted size, None if that is not a whole
	number of seconds"""
	length = int(ceil(estimate * (1 + MAX_ESTIMATE_ERROR))) + 2
	for _ in range(2):
		out = runner.cut(ffmpeg, tracks, seek_first, start, length)
		size = os.path.getsize(out) if out else 0
		if not size:
			return None
		if size >= wanted:
			break
		length = int(length * 1.1 * wanted / size) + 2
	exact = exact_length(out, length, wanted)
	if exact is None:
		return None
	whole = int(round(exact))
	return (whole if whole > 0 and abs(exact - whole) <= MAX_LENGTH_ERROR
	        else None)

def try_ffmpeg_cut(srs_data, runner, ffmpegs, cut, log):
	for number, ffmpeg in enumerate(ffmpegs):
		out = runner.cut(ffmpeg, *cut)
		size = os.path.getsize(out) if out else 0
		if (number == 0 and abs(size - srs_data.size) >
		    srs_data.size * MAX_SIZE_DIFFERENCE):
			return None  # the others don't differ that much
		if size != srs_data.size:
			continue
		crc = file_crc(out)
		text = ffmpeg_command(ffmpeg, *cut)
		if crc == srs_data.crc32:
			log(text)
			return out
		log("%s: %d bytes CRC %08X" % (text, srs_data.size, crc))
	return None

def describe(settings, start, end):
	return "%s-%s (%s)" % (clock_text(start), clock_text(end),
	                       describe_options(settings))

def describe_options(settings):
	video = next(t for t in settings.tracks if t.codec[0] == "V")
	parts = ["fps=" + video.fps if settings.fps else "no fps"]
	if settings.sei:
		parts.append(settings.sei)
	if any(t.delay for t in settings.tracks if t.codec[0] != "V"):
		parts.append("timeshift" if settings.timeshift else "no timeshift")
	if settings.start_time:
		parts.append("start time %d" % settings.start_time)
	return ", ".join(parts)

def clock_text(seconds):
	return "%d:%02d:%02d" % (seconds // 3600, seconds // 60 % 60, seconds % 60)

def stream_log(log, name):
	name = name.rsplit("/", 1)[-1]
	return lambda message: log("%s %s" % (name, message))

def main(argv=None):
	parser = argparse.ArgumentParser(description=(
		"Rebuild an .m2ts sample made with tsMuxeR or FFmpeg from an existing "
		".srs file by trying versions and settings."))
	parser.add_argument("srs", help="the .srs file of the sample")
	parser.add_argument("main", help="disc image, folder of an extracted "
		"disc image, .m2ts file or first RAR")
	parser.add_argument("-t", "--tsmuxer", action="append", required=True,
		help="tsMuxeR or FFmpeg executable or a folder with several versions. "
		"Can be used more than once: tried in this order, but tsMuxeR 2.7.0 "
		"always first.")
	parser.add_argument("-o", "--output", default=".", help="output folder")
	parser.add_argument("--temp", help="folder for the temporary files: needs "
		"space for the main stream up to the end of the sample")
	parser.add_argument("--stream", help="name of the .m2ts file in the disc "
		"image, e.g. 00001.m2ts (default: the largest and all others that "
		"are at least half its size)")
	parser.add_argument("-y", "--always-yes", action="store_true",
		help="overwrite an existing sample")
	args = parser.parse_args(argv)
	t0 = time.time()

	def log(message):
		print("%6.1fs %s" % (time.time() - t0, message))
		sys.stdout.flush()

	try:
		if file_type_info(args.srs).file_type != FileType.STREAM:
			raise RebuildError("Not an SRS file of an .m2ts sample")
		srs_data, tracks = sample_class_factory(
			FileType.STREAM).load_srs(args.srs)
		signature = bytes(tracks[1].signature_bytes)
		ffmpeg = is_ffmpeg_sample(signature)
		if not ffmpeg and (len(signature) < PACKET or
		                   signature[4:7] != b"\x47\x40\x00"):
			raise RebuildError("The sample was not made with tsMuxeR or FFmpeg")
		result = os.path.join(args.output, os.path.basename(
			srs_data.name.replace("\\", "/")))
		if os.path.exists(result) and not args.always_yes:
			raise RebuildError("%s exists already (-y to overwrite)" % result)
		tool = "FFmpeg" if ffmpeg else "tsMuxeR"
		muxers = (find_ffmpegs if ffmpeg else find_muxers)(args.tsmuxer)
		if not muxers:
			raise RebuildError("The sample was made with %s: no %s executable "
			                   "found, see tsmuxer_rebuild.md" % (tool, tool))
		main_streams, start_times = open_main(args.main, args.stream)
		log("Main stream: %s" % ", ".join(m.name for m, _ in main_streams))
		with tempfile.TemporaryDirectory(prefix="tsmuxer_rebuild_",
		                                 dir=args.temp) as folder:
			searches = []
			for number, (main_stream, languages) in enumerate(main_streams):
				own_folder = os.path.join(folder, str(number))
				os.mkdir(own_folder)
				searches.append(StreamSearch(
					Workspace(main_stream, own_folder), languages,
					log if len(main_streams) == 1 else stream_log(
						log, main_stream.name)))
			if ffmpeg:
				found = search_ffmpeg(srs_data, signature, searches, muxers,
				                      log)
			else:
				found = search(srs_data, signature, searches, muxers,
				               start_times, log)
			runs = sum(s.workspace.runs for s in searches)
			if not found:
				raise RebuildError("No settings found that give this sample "
				                   "(%d %s runs)" % (runs, tool))
			if not os.path.isdir(args.output):
				os.makedirs(args.output)
			shutil.move(found, result)
		log("Rebuilt %s (CRC %08X, %d %s runs)" % (
			result, srs_data.crc32, runs, tool))
	except (RebuildError, EnvironmentError) as error:
		print("%s" % error, file=sys.stderr)
		return 1
	return 0

if __name__ == "__main__":
	sys.exit(main())
