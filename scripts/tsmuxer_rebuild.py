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

"""Rebuild .m2ts samples that were cut with tsMuxeR from an existing SRS.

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

tsMuxeR itself is not included, see build_tsmuxer.sh. Example:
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
from collections import namedtuple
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
MAX_AUDIO_FRAME = 0.035
CALIBRATION_STARTS = (7, 11, 16)
TEST_SECONDS = 3
MARGIN_SECONDS = 20  # main file data copied after the cut end

Track = namedtuple("Track", "pid codec delay fps")
Muxer = namedtuple("Muxer", "path hdmv_option")
Settings = namedtuple("Settings", "muxer tracks languages fps sei timeshift")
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
	for name in ("STREAM", "CLIPINF"):
		for root in [r for r in os.listdir(folder) if r.lower() == "bdmv"]:
			for sub in os.listdir(os.path.join(folder, root)):
				path = os.path.join(folder, root, sub)
				if sub.lower() == name.lower() and os.path.isdir(path):
					for f in os.listdir(path):
						result["/BDMV/%s/%s" % (name, f)] = os.path.join(
							path, f)
	return result

def open_main(path, wanted=None):
	"""Returns (MainStream, {pid: language})"""
	def open_file(name):
		size = os.path.getsize(files[name])
		return MainStream(open(files[name], "rb"), [(0, size)], name)

	def open_extents(name):
		return MainStream(stream, files[name], name)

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
				return MainStream(stream, [(0, size)], path), {}
			# file of an extracted disc image
			files, open_name = folder_files(folder), open_file
			wanted = os.path.basename(path)
		else:
			files, open_name = DiscImage(stream).files(), open_extents

	streams = [name for name in files
	           if name.lower().startswith("/bdmv/stream/") and
	           name.lower().endswith(".m2ts") and (wanted or "") in name]
	if not streams:
		raise RebuildError("No .m2ts file found in the main file")
	main_stream = max((open_name(name) for name in sorted(streams)),
	                  key=lambda m: m.size)
	languages = {}
	info = "/BDMV/CLIPINF/%s.clpi" % main_stream.name.rsplit("/", 1)[1][:5]
	for name in files:
		if name.lower() == info.lower():
			clip = open_name(name)
			languages = clip_languages(clip.read(0, clip.size))
	return main_stream, languages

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

def find_muxers(paths):
	muxers = []
	for path in paths:
		nested = []
		found = [path]
		if os.path.isdir(path):
			# the folder itself first: the subfolders of build_tsmuxer.sh
			# have the same executables again
			for root, folders, names in os.walk(path):
				folders.sort()
				found = sorted(os.path.join(root, name) for name in names
				               if is_muxer_name(name))
				if found and root == path:
					break
				if root != path:
					nested.extend(found)
			else:
				found = nested
		for exe in found:
			if not os.path.isfile(exe) or not os.access(exe, os.X_OK):
				continue
			usage = run([exe])
			if "--no-hdmv-descriptor" in usage:
				option = ""  # default
			elif "--hdmv-descriptor" in usage:
				option = " --hdmv-descriptors"
			else:
				option = ""  # versions before the option always add them
			muxers.append(Muxer(os.path.abspath(exe), option))
	return muxers

def run(command):
	result = subprocess.run(command, stdout=subprocess.PIPE,
	                        stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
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

def make_meta(settings, source, start, end):
	"""The settings file like tsMuxerGUI makes it. start, end: seconds"""
	lines = ["MUXOPT --no-pcr-on-video-pid --new-audio-pes%s --vbr "
	         "--vbv-len=500 --cut-start=%dms --cut-end=%dms" % (
	         settings.muxer.hdmv_option, start * 1000, end * 1000)]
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

	def mux(self, settings, start, end):
		self.need(end + MARGIN_SECONDS)
		self.runs += 1
		meta = os.path.join(self.folder, "sample.meta")
		out = os.path.join(self.folder, "sample.m2ts")
		if os.path.exists(out):
			os.unlink(out)
		with open(meta, "w", encoding="utf-8") as f:
			f.write(make_meta(settings, self.source, start, end))
		run([settings.muxer.path, meta, out])
		return out if os.path.exists(out) else None

# search ----------------------------------------------------------------------
def first_clock(head, pts_offset):
	"""27 MHz time in the main file of the first PCR, modulo ATS_WRAP"""
	(ats,) = struct.unpack_from(">I", head)
	clock = (ats & (ATS_WRAP - 1)) + FIRST_PCR_DISTANCE
	return (clock - (pts_offset - VBV) * 300) % ATS_WRAP

def find_pts_offset(head):
	"""Time stamp a version starts with, from a cut without cut start"""
	limit = 2 * CLOCK * 300
	for offset in PTS_OFFSETS:
		# just before the start when an audio track has a negative delay
		if (first_clock(head, offset) + limit) % ATS_WRAP < 2 * limit:
			return offset
	return None

def without_time(head):
	"""The arrival time stamps of the first packets depend on the cut."""
	return b"\x00" * 4 + head[4:PACKET] + b"\x00" * 4 + head[PACKET + 4:]

def same_format(head, signature):
	return (len(head) >= len(signature) and
	        without_time(head)[:len(signature)] ==
	        without_time(signature)[:len(signature)])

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

def cut_starts(signature, fps, duration, pts_offset, behaviour=FRAME_AFTER):
	"""Possible cut starts, most likely first.

	The 30 bit arrival time stamp only has the time of the first PCR modulo
	39.8 seconds. Few of these times are also the time of a frame, or just
	after a whole second for audio frames."""
	result = {}
	base = first_clock(signature, pts_offset)
	while base < duration * CLOCK * 300:
		ticks = base / 300.
		base += ATS_WRAP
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
	except for the time stamps. Returns [(settings, time stamp offset)]"""
	result = []
	for langs in ([languages, {}] if languages else [{}]):
		selections = [tracks]
		for selection in selections:  # grows with the first one
			settings = Settings(muxer, selection, langs, True,
			                    "insertSEI, contSPS", True)
			head = test_cut(workspace, settings, 0)
			if len(head) < PACKET * 2:
				continue
			if head[4:PACKET] != signature[4:PACKET]:
				return result  # the PAT only depends on the version
			if same_format(head, signature):
				offset = find_pts_offset(head)
				if offset is not None:
					result.append((settings, offset))
			elif selection is tracks:
				selections.extend(itertools.islice(
					track_subsets(head, signature, tracks), 32))
	return result

def attempt_order(attempt):
	"""Most reliable first, then the ones that need the least data. The time
	of an audio frame says little: more wrong cut starts are possible."""
	start, number, _, behaviour = attempt
	return (start.option, behaviour == AUDIO_AFTER, start.seconds, number)

def search(srs_data, signature, workspace, muxers, languages, log):
	workspace.need(MARGIN_SECONDS)
	first = workspace.main.clock_at(0)
	last = workspace.main.clock_at(
		max(0, workspace.main.size - PACKET * 32768))
	if first is None or last is None:
		raise RebuildError("No clock found in the main stream")
	duration = ((last - first) % 2 ** 33) / float(CLOCK) + 1

	# 1) versions, tracks and languages: only needs the start of the main file
	attempts = []
	for number, muxer in enumerate(muxers):
		name = os.path.basename(muxer.path)
		tracks = parse_tracks(run([muxer.path, workspace.source]))
		video = [t for t in tracks if t.codec[0] == "V"]
		if not video or not video[0].fps:
			log("%s: main stream not supported" % name)
			continue
		formats = matching_formats(signature, workspace, muxer, tracks,
		                           languages)
		if not formats:
			log("%s: other output format" % name)
			continue
		# 2) cut starts
		starts = []
		for settings, offset in formats:
			behaviour = start_behaviour(workspace, settings, offset)
			starts = cut_starts(signature, video[0].fps, duration, offset,
			                    behaviour)
			for start in starts:
				attempts.append((start, number, settings, behaviour))
		log("%s: possible, cut starts: %s" % (
			name, ", ".join(clock_text(s.seconds) for s in starts) or "none"))

	# 3) and 4) all versions with the most likely cut start first
	attempts.sort(key=attempt_order)
	ends = {}  # cut start -> cut ends, best guess first
	for start, _, settings, _ in attempts:
		found = try_cut(srs_data, signature, workspace, settings,
		                start.seconds, int(ceil(duration)), ends, log)
		if found:
			return found
	return None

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
            log):
	name = os.path.basename(settings.muxer.path)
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
				crc = file_crc(out) if size == srs_data.size else None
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
			if number == 0:
				group_ends = ends[start]
				ends[start] = group_ends[:1] if crc is not None else (
					group_ends[:2])
	if not results:
		log("%s: %s: no match" % (name, clock_text(start)))
	return None

def describe(settings, start, end):
	video = next(t for t in settings.tracks if t.codec[0] == "V")
	parts = ["fps=" + video.fps if settings.fps else "no fps"]
	if settings.sei:
		parts.append(settings.sei)
	if any(t.delay for t in settings.tracks if t.codec[0] != "V"):
		parts.append("timeshift" if settings.timeshift else "no timeshift")
	return "%s-%s (%s)" % (clock_text(start), clock_text(end),
	                       ", ".join(parts))

def clock_text(seconds):
	return "%d:%02d:%02d" % (seconds // 3600, seconds // 60 % 60, seconds % 60)

def main(argv=None):
	parser = argparse.ArgumentParser(description=(
		"Rebuild an .m2ts sample made with tsMuxeR from an existing .srs "
		"file by trying tsMuxeR versions and settings."))
	parser.add_argument("srs", help="the .srs file of the sample")
	parser.add_argument("main", help="disc image, folder of an extracted "
		"disc image, .m2ts file or first RAR")
	parser.add_argument("-t", "--tsmuxer", action="append", required=True,
		help="tsMuxeR executable or a folder with several versions. "
		"Can be used more than once: tried in this order.")
	parser.add_argument("-o", "--output", default=".", help="output folder")
	parser.add_argument("--temp", help="folder for the temporary files: needs "
		"space for the main stream up to the end of the sample")
	parser.add_argument("--stream", help="name of the .m2ts file in the disc "
		"image, e.g. 00001.m2ts (default: the largest)")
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
		if len(signature) < PACKET or signature[4:7] != b"\x47\x40\x00":
			raise RebuildError("The sample was not made with tsMuxeR")
		result = os.path.join(args.output, os.path.basename(
			srs_data.name.replace("\\", "/")))
		if os.path.exists(result) and not args.always_yes:
			raise RebuildError("%s exists already (-y to overwrite)" % result)
		muxers = find_muxers(args.tsmuxer)
		if not muxers:
			raise RebuildError("No tsMuxeR executable found")
		main_stream, languages = open_main(args.main, args.stream)
		log("Main stream: %s" % main_stream.name)
		with tempfile.TemporaryDirectory(prefix="tsmuxer_rebuild_",
		                                 dir=args.temp) as folder:
			workspace = Workspace(main_stream, folder)
			found = search(srs_data, signature, workspace, muxers, languages,
			               log)
			if not found:
				raise RebuildError("No settings found that give this sample "
				                   "(%d tsMuxeR runs)" % workspace.runs)
			if not os.path.isdir(args.output):
				os.makedirs(args.output)
			shutil.move(found, result)
		log("Rebuilt %s (CRC %08X, %d tsMuxeR runs)" % (
			result, srs_data.crc32, workspace.runs))
	except (RebuildError, EnvironmentError) as error:
		print("%s" % error, file=sys.stderr)
		return 1
	return 0

if __name__ == "__main__":
	sys.exit(main())
