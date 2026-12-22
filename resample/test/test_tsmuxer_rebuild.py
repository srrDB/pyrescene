#!/usr/bin/env python
# -*- coding: utf-8 -*-

import io
import os
import shutil
import struct
import sys
import tempfile
import unittest

SCRIPTS = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                       "..", "..", "scripts")

if sys.version_info[0] >= 3:
	sys.path.insert(0, SCRIPTS)
	import tsmuxer_rebuild as tr
	sys.path.remove(SCRIPTS)

PROBE = """tsMuxeR version 2.6.15
Track ID:    4113
Stream type: H.264
Stream ID:   V_MPEG4/ISO/AVC
Stream info: Profile: High@4.1  Resolution: 1920:1080p  Frame rate: 23.976
Stream lang:

Track ID:    4354
Stream type: AC3
Stream ID:   A_AC3
Stream info: Bitrate: 192Kbps Sample Rate: 48KHz Channels: 2
Stream delay: -7

Track ID:    4608
Stream type: PGS
Stream ID:   S_HDMV/PGS
Stream info: Presentation Graphic Stream #0
"""

def pat_pmt(entries):
	pmt = b"\x02\xb0" + struct.pack("B", 13 + sum(map(len, entries)))
	pmt += b"\x00\x01\xc1\x00\x00\xf0\x01\xf0\x00" + b"".join(entries)
	pmt = b"\x00\x00\x00\x00\x47\x41\x00\x10\x00" + pmt + b"\x00" * 4
	return b"\x00" * 192 + pmt + b"\xff" * (192 - len(pmt))

def pcr_packet(ticks):
	pcr = struct.pack(">I", ticks >> 1) + struct.pack("B", (ticks & 1) << 7)
	packet = b"\x00" * 4 + b"\x47\x10\x01\x20\xb7\x10" + pcr
	return packet + b"\x00" * (192 - len(packet))

@unittest.skipIf(sys.version_info[0] < 3, "Python 3 script")
class TestTsmuxerRebuild(unittest.TestCase):
	def test_cut_starts(self):
		# arrival time stamps of real samples, main stream of 2 hours
		for ats, seconds, offset in ((0x0ecadae0, 900, 378000000),
		                             (0x28c89fc0, 240, 378000000),
		                             (0x0713f550, 240, 54000000)):
			starts = tr.cut_starts(struct.pack(">I", ats), "23.976", 7200,
			                       offset)
			self.assertEqual(seconds, starts[0].seconds)
			self.assertTrue(len(starts) < 10, starts)

	def test_cut_start_behaviour(self):
		# a cut start at 61 seconds with other versions
		frame = 90000 * 1001 / 24000.
		offset = 54000000
		for behaviour, ticks in (
				(tr.FRAME_AFTER, 1463 * frame),
				(tr.FRAME_BEFORE, 1456 * frame),
				(tr.AUDIO_AFTER, 61 * 90000 + 240)):
			clock = (offset - tr.VBV + round(ticks)) * 300
			head = struct.pack(">I", (clock - tr.FIRST_PCR_DISTANCE) %
			                   tr.ATS_WRAP)
			starts = tr.cut_starts(head, "23.976", 600, offset, behaviour)
			self.assertEqual(61, starts[0].seconds, behaviour)

	def test_split_part(self):
		# first two time stamps of a real sample: part 11 of a 60 s split
		head = bytearray(pat_pmt([]))
		head[0:4] = struct.pack(">I", 0x32e590a8)
		head[192:196] = struct.pack(">I", 0x32e5913c)
		self.assertEqual(148, tr.time_step(bytes(head)))
		starts = tr.cut_starts(bytes(head), "23.976", 5700, 378000000,
		                       tr.SPLIT_PART)
		self.assertEqual(604.312, round(starts[0].seconds, 3))
		options = tr.split_options(starts[0].seconds, 61, 225810432)
		self.assertEqual("--split-duration=60s", options[0])
		self.assertTrue("--split-size=200MB" in options, options)
		self.assertTrue(len(options) <= tr.MAX_SPLIT_OPTIONS)

	def test_muxers_in_folders(self):
		folder = tempfile.mkdtemp()
		try:
			for version in ("2.7.0", "2.6.12"):
				path = os.path.join(folder, version, "tsMuxeR.exe")
				os.makedirs(os.path.dirname(path))
				with open(path, "w") as f:
					f.write("#!/bin/sh\necho --hdmv-descriptors")
				os.chmod(path, 0o755)
			# not a program: skipped
			path = os.path.join(folder, "2.7.0", "tsMuxeR-other.exe")
			with open(path, "wb") as f:
				f.write(b"\x00\x01")
			os.chmod(path, 0o755)
			output = sys.stdout
			sys.stdout = io.StringIO()
			try:
				muxers = tr.find_muxers([folder])
			finally:
				sys.stdout = output
			if os.name != "nt":
				self.assertEqual(["2.7.0/tsMuxeR.exe", "2.6.12/tsMuxeR.exe"],
				                 [m.name for m in muxers])
			else:  # none of these files are Windows programs
				self.assertEqual([], muxers)
		finally:
			shutil.rmtree(folder)

	def test_whole_ticks(self):
		ats = struct.pack(">I", 0x0ecadae0)
		starts = tr.cut_starts(ats, "23.976", 6900, 378000000,
		                       tr.FRAME_AFTER, True)
		self.assertEqual([900, 899], [s.seconds for s in starts])

	def test_custom_start_time(self):
		# real sample: cut at 10:00 with a start time of 10:09:20
		ats = struct.pack(">I", 0x19c08770)
		self.assertEqual([], tr.cut_starts(ats, "23.976", 5257, 378000000,
		                                   tr.FRAME_AFTER, True))
		found = tr.shifted_starts(ats, "23.976", 5257, [])
		self.assertTrue((600, 1645200000) in [o[3:5] for o in found])
		# start time of a playlist first
		ticks = round(1463 * 90000 * 1001 / 24000.)
		clock = (46493 * 2 - tr.VBV + ticks) * 300 - tr.FIRST_PCR_DISTANCE
		found = tr.shifted_starts(struct.pack(">I", clock), "23.976", 5257,
		                          [46493])
		self.assertEqual((61, 46493, ticks), found[0][3:])
		self.assertEqual([], tr.shifted_starts(
			struct.pack(">I", clock + 1), "23.976", 5257, [46493]))

	def test_first_frame(self):
		def frame(ticks):
			pts = [0x21 | ticks >> 30 << 1, ticks >> 22 & 0xFF,
			       (ticks >> 15 & 0x7F) << 1 | 1, ticks >> 7 & 0xFF,
			       (ticks & 0x7F) << 1 | 1]
			data = (b"\x00\x00\x00\x00\x47\x50\x11\x10\x00\x00\x01\xe0\x00"
			        b"\x00\x80\x80\x05" + bytes(bytearray(pts)))
			return data + b"\xff" * (192 - len(data))
		# 25 fps with frames that are shown before the previous one
		order = [n + d for n in range(0, 300, 3) for d in (2, 0, 1)]
		data = b"".join(pcr_packet(n * 3600) + frame(90000 + n * 3600)
		                for n in [0] + order)
		main = tr.MainStream(io.BytesIO(data), [(0, len(data))], "")
		self.assertEqual(90000 * 4 + 3600, main.first_frame(0x1011, 4))
		self.assertEqual(None, main.first_frame(0x1011, 100))

	def test_time_overflow(self):
		# numbers of a real sample: 3821 packets, zero from the 1911th on
		normal = [1000 + i * 148 for i in range(500)]
		def last_block(count, convert):
			clock = 118125000000.
			increase = (2 ** 64 - 30000) / float(count)
			result = []
			for _ in range(count):
				clock += increase
				result.append(convert(int(clock)) % tr.ATS_WRAP)
			return result
		for count in (3821, 3822):
			times = normal + last_block(count, lambda c: c % 2 ** 64)
			wanted = normal + last_block(
				count, lambda c: c if c < 2 ** 63 else 2 ** 63)
			first = tr.overflow_start(times)
			self.assertEqual(500 + 1910, first)
			self.assertEqual(wanted, times[:first] + [0] * (count - 1910))
			fd, path = tempfile.mkstemp()
			try:
				with os.fdopen(fd, "wb") as f:
					for time in times:
						f.write(struct.pack(">I", time) + b"\x47" * 188)
				self.assertTrue(tr.overflow_times(path))
				with open(path, "rb") as f:
					data = f.read()
				self.assertEqual(wanted, [
					struct.unpack_from(">I", data, o)[0]
					for o in range(0, len(data), 192)])
				self.assertTrue(all(
					data[o + 4:o + 192] == b"\x47" * 188
					for o in range(0, len(data), 192)))
			finally:
				os.unlink(path)
		self.assertEqual(None, tr.overflow_start(normal))

	def test_attempt_order(self):
		late = (tr.CutStart(7557, 0, 0.), 1, None, tr.FRAME_AFTER)
		early = (tr.CutStart(240, 0, 0.5), 2, None, tr.FRAME_AFTER)
		audio = (tr.CutStart(100, 0, 0.), 3, None, tr.AUDIO_AFTER)
		other = (tr.CutStart(239, 1, 0.5), 2, None, tr.FRAME_AFTER)
		self.assertEqual([early, late, audio, other], sorted(
			[audio, other, late, early], key=tr.attempt_order))

	def test_pts_offset(self):
		for offset in tr.PTS_OFFSETS:
			for first in (3754, 0, -630):  # -630: audio delay of -7 ms
				clock = ((offset - tr.VBV + first) * 300 -
				         tr.FIRST_PCR_DISTANCE)
				head = struct.pack(">I", clock % tr.ATS_WRAP)
				self.assertEqual(offset, tr.find_pts_offset(head))

	def test_same_format(self):
		head = pat_pmt([b"\x1b\xf0\x11\xf0\x00"])
		other = b"\x01" * 4 + head[4:192] + b"\x02" * 4 + head[196:]
		self.assertTrue(tr.same_format(head, other[:256]))
		self.assertFalse(tr.same_format(head, other[:204] + b"\x55"))
		self.assertFalse(tr.same_format(b"", other[:256]))
		# continuity counters go on in the next part of a split
		other = bytearray(other)
		other[7], other[199] = 0x05, 0x15
		self.assertTrue(tr.same_format(head, bytes(other[:256])))

	def test_variants(self):
		tracks = tr.parse_tracks(PROBE)
		settings = tr.Settings(None, tracks, {}, True, "", True)
		self.assertEqual([10, 10], [len(g) for g in tr.variants(settings)])
		# SEI options are for H.264 only
		tracks[0] = tracks[0]._replace(codec="V_MPEGH/ISO/HEVC")
		self.assertEqual([2, 2], [len(g) for g in tr.variants(settings)])
		settings = settings._replace(tracks=tracks[:1])
		self.assertEqual([1, 1], [len(g) for g in tr.variants(settings)])

	@unittest.skipIf(os.name == "nt", "uses shell scripts")
	def test_find_muxers(self):
		folder = tempfile.mkdtemp()
		try:
			build = os.path.join(folder, "build-2.7.0", "tsMuxer")
			os.makedirs(build)
			names = ("tsmuxer-2.7.0", "tsmuxer-2.6.15", "tsMuxeRGUI",
			         "tsmuxer.log", os.path.join(build, "tsmuxer"))
			for name in names:
				path = os.path.join(folder, name)
				with open(path, "w") as f:
					f.write("#!/bin/sh\n")
				os.chmod(path, 0o755)
			found = [os.path.basename(m.path)
			         for m in tr.find_muxers([folder])]
			self.assertEqual(["tsmuxer-2.7.0", "tsmuxer-2.6.15"], found)
			found = tr.find_muxers([os.path.join(folder, "build-2.7.0")])
			self.assertEqual(1, len(found))
		finally:
			shutil.rmtree(folder)

	def test_meta(self):
		tracks = tr.parse_tracks(PROBE)
		self.assertEqual([4113, 4354, 4608], [t.pid for t in tracks])
		self.assertEqual([0, -7, 0], [t.delay for t in tracks])
		settings = tr.Settings(tr.Muxer("", "", ""), tracks, {4354: "eng"}, True,
		                       "insertSEI, contSPS", True)
		lines = tr.make_meta(settings, "in.m2ts", 900, 970).splitlines()
		self.assertTrue(lines[0].endswith(
			"--cut-start=900000ms --cut-end=970000ms"))
		self.assertEqual('V_MPEG4/ISO/AVC, "in.m2ts", fps=23.976, '
		                 'insertSEI, contSPS, track=4113', lines[1])
		self.assertEqual('A_AC3, "in.m2ts", timeshift=-7ms, track=4354, '
		                 'lang=eng', lines[2])
		self.assertTrue("fps=23.976, track=4608" in lines[3])

	def test_track_subsets(self):
		tracks = tr.parse_tracks(PROBE)
		entries = [b"\x1b\xf0\x11\xf0\x02\x05\x00", b"\x81\xf1\x00\xf0\x00",
		           b"\x90\xf2\x00\xf0\x03\x0a\x01\x00"]
		full = pat_pmt(entries)
		self.assertEqual(entries, tr.parse_pmt(full)[1])
		self.assertEqual([], list(tr.track_subsets(full, full, tracks)))
		found = list(tr.track_subsets(full, pat_pmt(entries[:2]), tracks))
		self.assertEqual([tracks[:2]], found)

	def test_main_stream(self):
		# a stream in two parts of a disc image, one second per packet
		data = b"".join(pcr_packet(1000 + i * 90000) for i in range(100))
		image = b"x" * 50 + data[:7000] + b"y" * 30 + data[7000:]
		main = tr.MainStream(io.BytesIO(image), [
			(50, 7000), (7080, len(data) - 7000)], "")
		self.assertEqual(data, main.read(0, len(data) + 10))
		self.assertEqual(data[6900:7200], main.read(6900, 300))
		self.assertEqual(1000 + 40 * 90000, main.clock_at(40 * 192))

	def test_extracted_disc(self):
		folder = tempfile.mkdtemp()
		try:
			small, large = pcr_packet(0) * 3, pcr_packet(90000) * 5
			clpi = (b"HDMV0200" + struct.pack(">II", 0, 20) + b"\x00" * 8 +
			        b"\x00\x01" + b"\x00" * 4 + b"\x01\x00\x01\x00" +
			        b"\x11\x00\x05\x86\x61deu")
			mpls = (b"MPLS0200" + struct.pack(">I", 12) + b"\x00" * 6 +
			        b"\x00\x01" + b"\x00" * 16 + struct.pack(">I", 46493))
			for name, data in (("STREAM/00000.m2ts", b"x" * 10),
			                   ("STREAM/00001.m2ts", small),
			                   ("STREAM/00006.m2ts", large),
			                   ("CLIPINF/00006.clpi", clpi),
			                   ("PLAYLIST/00000.mpls", mpls)):
				path = os.path.join(folder, "BDMV", name)
				if not os.path.isdir(os.path.dirname(path)):
					os.makedirs(os.path.dirname(path))
				with open(path, "wb") as f:
					f.write(data)
			for path, wanted in ((folder, None), (folder, "00006"),
			                     (os.path.join(folder, "BDMV"), None),
			                     (os.path.join(folder, "BDMV", "STREAM",
			                                   "00006.m2ts"), None)):
				streams, times = tr.open_main(path, wanted)
				names = [m.name[-10:] for m, _ in streams]
				# not large enough for an episode: 00000
				if wanted or path.endswith(".m2ts"):
					self.assertEqual(["00006.m2ts"], names)
				else:
					self.assertEqual(["00001.m2ts", "00006.m2ts"], names)
				for main, languages in streams[:-1]:
					main.stream.close()
				main, languages = streams[-1]
				self.assertEqual([46493], times)
				self.assertEqual("/BDMV/STREAM/00006.m2ts", main.name)
				self.assertEqual(large, main.read(0, 5000))
				self.assertEqual({0x1100: "deu"}, languages)
				main.stream.close()
			((main, languages),), _ = tr.open_main(folder, "00001")
			self.assertEqual((small, {}), (main.read(0, 5000), languages))
			main.stream.close()
			self.assertRaises(tr.RebuildError, tr.open_main, folder, "9")
		finally:
			shutil.rmtree(folder)

	def test_ffmpeg_names(self):
		for name in ("ffmpeg", "ffmpeg.exe", "ffmpeg-2.7", "ffmpeg-n4.2.11"):
			self.assertTrue(tr.is_ffmpeg_name(name), name)
		for name in ("ffmpeg-source", "build-ffmpeg-2.7", "ffmpeg-2.7.log",
		             "tsmuxer-2.7.0", "ffmpeg_g"):
			self.assertFalse(tr.is_ffmpeg_name(name), name)

	def test_ffmpeg_signature(self):
		sdt = (b"\x0d\x9e\xe2\x02\x47\x40\x11\x10\x00\x42\xf0\x25\x00\x01"
		       b"\xc1\x00\x00\x00\x01\xff\x00\x01\xfc\x80\x14\x48\x12\x01"
		       b"\x06FFmpeg\x09Service01").ljust(256, b"\xff")
		self.assertTrue(tr.is_ffmpeg_sample(sdt))
		self.assertFalse(tr.is_ffmpeg_sample(sdt.replace(b"FF", b"XX")))
		self.assertFalse(tr.is_ffmpeg_sample(pat_pmt([])))

	def test_ffmpeg_cuts(self):
		# 100 bytes each second, 200 between 600 and 660; 10 not used
		timeline = tr.Timeline.__new__(tr.Timeline)
		timeline.points = [(0., 0), (600., 60000), (660., 72000),
		                   (1200., 126000)]
		timeline.duration = 1200.
		self.assertEqual(66000, timeline.position(630))
		cuts = tr.ffmpeg_cuts(timeline, 190 * 60, 10)
		cost, start, length = cuts[0]
		self.assertEqual((0, 600), (cost, start))
		self.assertAlmostEqual(60, length, delta=0.1)
		# not enough left
		self.assertTrue(all(c[1] < 1075 for c in cuts))

	def test_ffmpeg_output(self):
		# old versions and 4.3 and later have other PIDs
		for pmt, video, audio in ((0x1000, 0x100, 0x101),
		                          (0x100, 0x1011, 0x1100)):
			def packet(pid, payload, start=0x40):
				return (b"\x00" * 4 + struct.pack(
					">BHB", 0x47, start << 8 | pid, 0x10) +
					payload).ljust(192, b"\xff")
			pat = packet(0, b"\x00\x00\xb0\x0d\x00\x01\xc1\x00\x00\x00\x01" +
			             struct.pack(">H", 0xE000 | pmt))
			entries = b"".join(struct.pack(">BHH", kind, 0xE000 | pid, 0xF000)
			                   for kind, pid in ((0x1b, video), (0x82, audio)))
			table = packet(pmt, struct.pack(
				">BBHHBBBHH", 0, 2, 0xB000 | len(entries) + 13, 1, 0xC1, 0, 0,
				0xE000 | video, 0xF000) + entries)
			data = packet(0x11, b"") + pat + table
			for second in range(1, 11):
				ticks = second * 90000
				data += packet(video, b"\x00\x00\x01\xe0\x00\x00\x80\x80\x05" +
					bytes(bytearray((0x21 | ticks >> 29 & 14, ticks >> 22 & 255,
					ticks >> 14 & 254 | 1, ticks >> 7 & 255,
					ticks << 1 & 254 | 1))))
				data += packet(video, b"", 0) + packet(audio, b"")
			self.assertEqual((pmt, video), tr.output_pids(data))
			fd, path = tempfile.mkstemp()
			try:
				with os.fdopen(fd, "wb") as f:
					f.write(data)
				self.assertEqual(30 * 192, tr.track_size(path))
				# three packets each second, after the first three
				for second, end in ((None, 3), (1, 4), (6, 21), (7, 22),
				                    (10, 33)):
					self.assertEqual(
						second and second * 90000,
						tr.last_video_time(path, video, end * 192))
				self.assertAlmostEqual(6, tr.exact_length(path, 10, 21 * 192))
				self.assertEqual(None, tr.exact_length(
					path, 10, len(data) + 192))
			finally:
				os.unlink(path)

	def test_ffmpeg_tracks(self):
		options = list(tr.ffmpeg_track_options([1], [2, 3], [4]))
		self.assertEqual([[1, 2, 3, 4], [1, 2, 3], [1, 2], [1, 3], [1], [1, 2]],
		                 [pids for _, pids in options])
		self.assertEqual((), options[-1][0])

	def test_search_order(self):
		# the best version for each episode before the other versions
		class FakeWorkspace(object):
			def clear(self):
				pass
		tried = []
		def find_attempts(signature, current, muxers):
			for start in (tr.CutStart(900, 0, 0.), tr.CutStart(899, 1, 0.)):
				for number in (0, 1):
					current.attempts.append((start, number, None, None))
		def try_attempts(srs_data, signature, current, attempts, quick):
			for start, number, _, _ in attempts:
				tried.append((current.log, start.seconds, number) +
				             (("quick",) if quick else ()))
		def try_custom_starts(srs_data, signature, current, start_times):
			tried.append((current.log, "custom"))
		names = ("find_attempts", "try_attempts", "try_custom_starts")
		originals = [getattr(tr, name) for name in names]
		try:
			for name, fake in zip(names, (find_attempts, try_attempts,
			                              try_custom_starts)):
				setattr(tr, name, fake)
			for streams in ("ab", "c"):
				self.assertEqual(None, tr.search(None, None, [
					tr.StreamSearch(FakeWorkspace(), {}, name)
					for name in streams], [], [], None))
		finally:
			for name, original in zip(names, originals):
				setattr(tr, name, original)
		self.assertEqual(
			[("a", 900, 0, "quick"), ("b", 900, 0, "quick"),
			 ("a", 900, 0), ("b", 900, 0),
			 ("a", 900, 1), ("a", 899, 0), ("a", 899, 1),
			 ("b", 900, 1), ("b", 899, 0), ("b", 899, 1),
			 ("a", "custom"), ("b", "custom"),
			 ("c", 900, 0), ("c", 900, 1), ("c", 899, 0), ("c", 899, 1),
			 ("c", "custom")], tried)

	def test_quick_cut(self):
		# the other settings are only tried when the size is right
		signature = b"x" * 256
		class FakeWorkspace(object):
			sizes = []
			def mux(self, settings, start, end):
				self.sizes.append(settings.sei)
				return path
		track = tr.Track(4113, "V_MPEG4/ISO/AVC", 0, "23.976")
		settings = tr.Settings(tr.Muxer("", "", "name"), [track], {}, True, "",
		                       True)
		fd, path = tempfile.mkstemp()
		os.write(fd, signature)
		os.close(fd)
		original = tr.test_cut
		tr.test_cut = lambda *_: signature
		try:
			for size, quick, runs in ((300, True, 1), (256, True, 6),
			                          (300, False, 6)):
				srs = type("Srs", (), {"size": size, "crc32": 1})
				FakeWorkspace.sizes = []
				self.assertEqual(None, tr.try_cut(
					srs, signature, FakeWorkspace(), settings, 900, 3000,
					{900: [960]}, lambda _: None, quick))
				self.assertEqual(runs, len(FakeWorkspace.sizes), (size, quick))
		finally:
			tr.test_cut = original
			os.unlink(path)

	def test_clip_languages(self):
		streams = (b"\x10\x11\x05\x1b\x61\x30\x00\x00"
		           b"\x11\x00\x05\x86\x61deu"
		           b"\x12\x00\x05\x90tur\x00")
		clpi = b"HDMV0200" + struct.pack(">II", 0, 20) + b"\x00" * 4
		clpi += (b"\x00\x00\x00\x00\x00\x01" + b"\x00" * 4 + b"\x01\x00" +
		         b"\x03\x00" + streams)
		self.assertEqual({0x1100: "deu", 0x1200: "tur"},
		                 tr.clip_languages(clpi))
		self.assertEqual({}, tr.clip_languages(b"HDMV"))

if __name__ == "__main__":
	unittest.main()
