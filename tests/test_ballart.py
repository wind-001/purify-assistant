"""purify.ballart 单元测试:帧数/尺寸/缓存/缺资源/超采样热路径耗时。"""

from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest

from PIL import Image

from purify import ballart


class BallArtResourceTests(unittest.TestCase):
    """不依赖 Tk root 的参数边界与资源解析测试。"""

    def setUp(self):
        ballart.clear_cache()

    def tearDown(self):
        ballart.clear_cache()

    def test_missing_face_returns_empty_pair(self):
        missing = os.path.join(tempfile.gettempdir(), "__purify_no_such_face__.png")
        art, glass = ballart.build(64, face_file=missing)
        self.assertEqual(art, [])
        self.assertEqual(glass, [])
        stats = ballart.cache_stats()
        self.assertEqual(stats["entries"], 0)
        self.assertEqual(stats["builds"], 0)
        self.assertGreaterEqual(stats["errors"], 1)

    def test_invalid_size_returns_empty_pair(self):
        for bad in (0, -8, "not-a-number", None):
            self.assertEqual(ballart.build(bad), ([], []))

    def test_default_face_resolves_from_project_root(self):
        path = ballart.resource_path("assets/ball_face.png")
        self.assertTrue(os.path.isfile(path))
        self.assertEqual(
            os.path.normcase(os.path.basename(path)),
            os.path.normcase("ball_face.png"),
        )

    def test_meipass_has_priority_for_relative_assets(self):
        with tempfile.TemporaryDirectory() as td:
            assets = os.path.join(td, "assets")
            os.makedirs(assets)
            bundled = os.path.join(assets, "ball_face.png")
            with open(bundled, "wb") as fh:
                fh.write(b"placeholder")
            sentinel = object()
            had = getattr(sys, "_MEIPASS", sentinel)
            sys._MEIPASS = td
            try:
                resolved = ballart.resource_path("assets/ball_face.png")
                self.assertEqual(
                    os.path.normcase(os.path.abspath(resolved)),
                    os.path.normcase(os.path.abspath(bundled)),
                )
            finally:
                if had is sentinel:
                    if hasattr(sys, "_MEIPASS"):
                        del sys._MEIPASS
                else:
                    sys._MEIPASS = had

    def test_build_without_tk_root_degrades_safely(self):
        root = getattr(ballart.tkinter, "_default_root", None) if ballart.tkinter else None
        if root is not None:
            self.skipTest("当前进程已有 Tk root,无法验证无 root 降级")
        art, glass = ballart.build(64)
        self.assertEqual((art, glass), ([], []))
        stats = ballart.cache_stats()
        self.assertEqual(stats["entries"], 0)
        self.assertGreaterEqual(stats["errors"], 1)


class BallArtTkTests(unittest.TestCase):
    """需要 Tk root 的渲染与缓存测试;环境不可用时整体跳过。"""

    @classmethod
    def setUpClass(cls):
        try:
            import tkinter as tk
        except Exception as exc:  # pragma: no cover - headless
            raise unittest.SkipTest(f"tkinter 不可用: {exc}")
        try:
            root = tk.Tk()
        except Exception as exc:  # pragma: no cover - no display
            raise unittest.SkipTest(f"无法创建 Tk root: {exc}")
        root.withdraw()
        try:
            from PIL import ImageTk
        except Exception as exc:  # pragma: no cover - Pillow 无 Tk 支持
            root.destroy()
            raise unittest.SkipTest(f"PIL.ImageTk 不可用: {exc}")
        cls._tk = tk
        cls.root = root
        cls.ImageTk = ImageTk

    @classmethod
    def tearDownClass(cls):
        ballart.clear_cache()
        try:
            cls.root.destroy()
        except Exception:
            pass

    def setUp(self):
        ballart.clear_cache()
        self.addCleanup(ballart.clear_cache)

    def _rgba(self, photo):
        return self.ImageTk.getimage(photo).convert("RGBA")

    # -- 基本契约 ---------------------------------------------------------
    def test_build_frame_counts_sizes_and_types(self):
        art, glass = ballart.build(128)
        self.assertGreaterEqual(len(art), 8)
        self.assertGreaterEqual(len(glass), 4)
        for photo in list(art) + list(glass):
            self.assertIsInstance(photo, self.ImageTk.PhotoImage)
            self.assertEqual(photo.width(), 128)
            self.assertEqual(photo.height(), 128)

    def test_art_frames_are_masked_and_all_different(self):
        size = 96
        art, _ = ballart.build(size)
        frames = [self._rgba(p) for p in art]
        for im in frames:
            self.assertEqual(im.size, (size, size))
            self.assertEqual(im.mode, "RGBA")
            # 圆形遮罩:四角透明,中心不透明
            self.assertEqual(im.getpixel((0, 0))[3], 0)
            self.assertEqual(im.getpixel((size - 1, size - 1))[3], 0)
            self.assertEqual(im.getpixel((size // 2, size // 2))[3], 255)
        payloads = [im.tobytes() for im in frames]
        self.assertEqual(len(set(payloads)), len(payloads))
        # 缩放档位从静止到推近单调递增
        zooms = list(ballart.ZOOMS)
        self.assertGreaterEqual(len(zooms), 8)
        self.assertEqual(zooms, sorted(zooms))
        self.assertLess(zooms[0], zooms[-1])

    def test_zoom_frames_push_in_towards_center(self):
        # 合成图:中间 60% 蓝,左右各 20% 红。推近后画面两侧的红边被裁掉,
        # 同一屏幕位置(离左边 12%)从红变蓝,证明镜头是向中心推近而不是拉远。
        size = 128
        with tempfile.TemporaryDirectory() as td:
            face = os.path.join(td, "bands.png")
            img = Image.new("RGB", (300, 300), (220, 40, 40))
            img.paste((40, 80, 220), (60, 0, 240, 300))
            img.save(face)

            art, _ = ballart.build(size, face_file=face)
            self.assertGreaterEqual(len(art), 8)
            first = self._rgba(art[0])
            last = self._rgba(art[-1])
            probe = (int(size * 0.12), size // 2)
            fr, fg, fb, fa = first.getpixel(probe)
            lr, lg, lb, la = last.getpixel(probe)
            self.assertGreater(fa, 200)
            self.assertGreater(la, 200)
            self.assertGreater(fr, fb)  # 静止帧该位置是红边
            self.assertGreater(lb, lr)  # 推近帧该位置已进入蓝色中心

    def test_glass_frames_fade_out(self):
        size = 128
        _, glass = ballart.build(size)
        frames = [self._rgba(p) for p in glass]
        self.assertGreaterEqual(len(frames), 4)
        center_alphas = [im.getpixel((size // 2, size // 2))[3] for im in frames]
        self.assertEqual(center_alphas, list(ballart.GLASS_ALPHAS)[: len(frames)])
        self.assertEqual(center_alphas, sorted(center_alphas, reverse=True))
        self.assertGreater(center_alphas[-1], 0)
        self.assertLess(center_alphas[-1], center_alphas[0])
        for im in frames:
            self.assertEqual(im.getpixel((0, 0))[3], 0)  # 圆角外透明
        # 暖橙描边:顶部描边像素偏橙(红 > 蓝)且不透明度高
        top_border = frames[0].getpixel((size // 2, int(size * 0.07) + 1))
        self.assertGreater(top_border[3], 150)
        self.assertGreater(top_border[0], top_border[2])

    # -- 缓存行为 ---------------------------------------------------------
    def test_repeat_call_returns_same_cached_objects(self):
        first = ballart.build(96)
        second = ballart.build(96)
        self.assertIs(first[0][0], second[0][0])
        self.assertIs(first[1][0], second[1][0])
        self.assertEqual(len(first[0]), len(second[0]))
        stats = ballart.cache_stats()
        self.assertEqual(stats["hits"], 1)
        self.assertEqual(stats["misses"], 1)
        self.assertEqual(stats["builds"], 1)
        self.assertEqual(stats["entries"], 1)

    def test_clear_cache_resets_stats_and_rebuilds(self):
        first = ballart.build(64)
        ballart.build(64)  # 命中
        ballart.clear_cache()
        stats = ballart.cache_stats()
        for name in ("hits", "misses", "builds", "evictions", "errors", "entries"):
            self.assertEqual(stats[name], 0, name)
        second = ballart.build(64)
        self.assertIsNot(first[0][0], second[0][0])
        stats = ballart.cache_stats()
        self.assertEqual(stats["hits"], 0)
        self.assertEqual(stats["misses"], 1)
        self.assertEqual(stats["builds"], 1)
        self.assertEqual(stats["entries"], 1)

    def test_lru_eviction_prefers_least_recently_used(self):
        old_max = ballart.CACHE_MAXSIZE
        ballart.CACHE_MAXSIZE = 2
        self.addCleanup(setattr, ballart, "CACHE_MAXSIZE", old_max)

        a = ballart.build(48)  # [48]
        b = ballart.build(56)  # [48, 56]
        hit_a = ballart.build(48)  # 命中 → [56, 48]
        self.assertIs(hit_a[0][0], a[0][0])
        c = ballart.build(64)  # 未命中,淘汰最久未用的 56 → [48, 64]
        self.assertIsNot(ballart.build(56)[0][0], b[0][0])  # 淘汰 48 → [64, 56]
        self.assertIs(ballart.build(64)[0][0], c[0][0])  # 仍命中
        self.assertIsNot(ballart.build(48)[0][0], a[0][0])  # 淘汰 56 → [64, 48]

        stats = ballart.cache_stats()
        self.assertEqual(stats["entries"], 2)
        self.assertEqual(stats["maxsize"], 2)
        self.assertEqual(stats["hits"], 2)
        self.assertEqual(stats["misses"], 5)
        self.assertEqual(stats["builds"], 5)
        self.assertEqual(stats["evictions"], 3)

    def test_mtime_change_invalidates_cache(self):
        with tempfile.TemporaryDirectory() as td:
            face = os.path.join(td, "face.png")
            Image.new("RGB", (240, 120), (220, 60, 60)).save(face)
            first = ballart.build(64, face_file=face)
            self.assertGreaterEqual(len(first[0]), 8)
            again = ballart.build(64, face_file=face)
            self.assertIs(first[0][0], again[0][0])
            st = os.stat(face)
            os.utime(face, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))
            changed = ballart.build(64, face_file=face)
            self.assertIsNot(first[0][0], changed[0][0])
            stats = ballart.cache_stats()
            self.assertEqual(stats["hits"], 1)
            self.assertEqual(stats["misses"], 2)
            self.assertEqual(stats["builds"], 2)

    def test_bundled_face_via_meipass(self):
        with tempfile.TemporaryDirectory() as td:
            assets = os.path.join(td, "assets")
            os.makedirs(assets)
            bundled = os.path.join(assets, "ball_face.png")
            Image.new("RGB", (192, 192), (30, 120, 220)).save(bundled)
            sentinel = object()
            had = getattr(sys, "_MEIPASS", sentinel)
            sys._MEIPASS = td
            try:
                art, glass = ballart.build(64)
                self.assertGreaterEqual(len(art), 8)
                self.assertGreaterEqual(len(glass), 4)
                r, g, b, a = self._rgba(art[0]).getpixel((32, 32))
                self.assertGreater(a, 200)
                self.assertGreater(b, 150)  # 用的是 _MEIPASS 里的蓝色合成图
                self.assertLess(r, 100)
            finally:
                ballart.clear_cache()
                if had is sentinel:
                    if hasattr(sys, "_MEIPASS"):
                        del sys._MEIPASS
                else:
                    sys._MEIPASS = had

    # -- 性能 -------------------------------------------------------------
    def test_128px_cold_and_warm_timing(self):
        ballart.clear_cache()
        t0 = time.perf_counter()
        art, glass = ballart.build(128)
        cold_ms = (time.perf_counter() - t0) * 1000.0
        self.assertGreaterEqual(len(art), 8)
        self.assertGreaterEqual(len(glass), 4)

        warm_samples = []
        again = None
        for _ in range(5):
            t0 = time.perf_counter()
            again = ballart.build(128)
            warm_samples.append((time.perf_counter() - t0) * 1000.0)
        self.assertIs(again[0][0], art[0])
        warm_ms = min(warm_samples)

        print(
            f"\n[ballart] 128px cold={cold_ms:.2f}ms "
            f"warm_best={warm_ms:.3f}ms warm_avg={sum(warm_samples) / len(warm_samples):.3f}ms"
        )
        # 目标: 128px 冷 <120ms、热 <5ms;测试机可能受并行任务干扰,这里只做宽松上限断言
        self.assertLess(cold_ms, 1500.0)
        self.assertLess(warm_ms, 50.0)
        stats = ballart.cache_stats()
        self.assertEqual(stats["hits"], 5)
        self.assertEqual(stats["misses"], 1)
        self.assertEqual(stats["builds"], 1)


if __name__ == "__main__":
    unittest.main()
