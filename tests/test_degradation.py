"""退化算子、数据重生成与教师端退化配置测试。"""
from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import numpy as np
from django.contrib.auth.models import User
from django.test import TestCase
from PIL import Image

from competition.config import get_task
from competition.models import AppSetting, Profile, Submission
from competition.research import degradation, params
from competition.services import data_prep
from tests.utils import Workspace, _color_image


def _make_mock_sidd(root: Path, scene_name: str = "0001_MOCK_SCENE", size: int = 160) -> Path:
    scene_dir = root / "sidd" / "Data" / scene_name
    scene_dir.mkdir(parents=True, exist_ok=True)
    clean = _color_image(size=size, seed=42)
    noisy = degradation.gaussian_noise(clean, sigma=20.0, seed=7)
    Image.fromarray(clean, "RGB").save(scene_dir / "0001_GT_SRGB_010.PNG")
    Image.fromarray(noisy, "RGB").save(scene_dir / "0001_NOISY_SRGB_010.PNG")
    return root / "sidd"


class DegradationOperatorTests(TestCase):
    def test_all_synthetic_operators_deterministic_and_bounded(self):
        clean = _color_image(size=64, seed=1)
        specs = [
            {"kind": "gaussian", "sigma": 40, "seed": 123},
            {"kind": "salt_pepper", "amount": 0.12, "salt_ratio": 0.5, "seed": 123},
            {"kind": "poisson", "peak": 15, "seed": 123},
            {"kind": "speckle", "speckle_sigma": 0.3, "seed": 123},
            {"kind": "gaussian_sp", "sigma": 30, "amount": 0.08, "salt_ratio": 0.5, "seed": 123},
            {"kind": "blur_gaussian", "blur_sigma": 1.8, "sigma": 20, "seed": 123},
        ]
        for spec in specs:
            out1 = degradation.apply_degradation(clean, spec)
            out2 = degradation.apply_degradation(clean, spec)
            self.assertEqual(out1.dtype, np.uint8)
            self.assertEqual(out1.shape, clean.shape)
            np.testing.assert_array_equal(out1, out2)
            self.assertLess(degradation.psnr_of_pair(out1, clean), 40.0)

    def test_stronger_sigma_produces_lower_psnr(self):
        clean = _color_image(size=64, seed=2)
        mild = degradation.gaussian_noise(clean, sigma=10, seed=5)
        heavy = degradation.gaussian_noise(clean, sigma=60, seed=5)
        self.assertGreater(
            degradation.psnr_of_pair(mild, clean),
            degradation.psnr_of_pair(heavy, clean),
        )


class StaffDegradationBackendTests(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.ws = Workspace()
        cls.sidd_root = _make_mock_sidd(cls.ws.root)

    @classmethod
    def tearDownClass(cls):
        cls.ws.cleanup()
        super().tearDownClass()

    def setUp(self):
        self.teacher = User.objects.create_user(
            username="teacher", password="pass12345", is_staff=True
        )
        self.student = User.objects.create_user(username="20260001", password="pass12345")
        Profile.objects.create(
            user=self.student,
            student_id="20260001",
            real_name="张三",
            contest_code="S001",
            must_change_password=False,
        )

    def test_non_staff_cannot_modify_degradation(self):
        self.client.force_login(self.student)
        resp = self.client.post("/staff/degradation/", {"action": "save_only"})
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/admin/login/", resp["Location"])

    def test_save_only_persists_overrides_and_validates_bounds(self):
        self.client.force_login(self.teacher)
        bad = self.client.post(
            "/staff/degradation/",
            {
                "action": "save_only",
                "crop_size": "768",
                "kind_D01": "gaussian",
                "sigma_D01": "999",
            },
        )
        self.assertEqual(bad.status_code, 302)
        self.assertEqual(AppSetting.get().degradation_overrides, {})

        ok = self.client.post(
            "/staff/degradation/",
            {
                "action": "save_only",
                "crop_size": "512",
                "kind_D01": "gaussian_sp",
                "scene_D01": "0001_MOCK_SCENE",
                "sigma_D01": "45",
                "amount_D01": "0.10",
                "salt_ratio_D01": "0.5",
                "peak_D01": "30",
                "speckle_sigma_D01": "0.25",
                "blur_sigma_D01": "1.5",
                "seed_D01": "777",
            },
        )
        self.assertEqual(ok.status_code, 302)
        saved = AppSetting.get().degradation_overrides
        self.assertEqual(saved["crop_size"], 512)
        self.assertEqual(saved["images"]["D01"]["kind"], "gaussian_sp")
        self.assertEqual(saved["images"]["D01"]["sigma"], 45.0)
        self.assertEqual(saved["images"]["D01"]["amount"], 0.1)

    def test_apply_regenerates_images_baselines_and_updates_task_view(self):
        self.client.force_login(self.teacher)
        with patch.object(params, "DEFAULT_SIDD_ROOT", str(self.sidd_root)):
            resp = self.client.post(
                "/staff/degradation/",
                {
                    "action": "apply",
                    "crop_size": "128",
                    "kind_D01": "gaussian",
                    "scene_D01": "0001_MOCK_SCENE",
                    "sigma_D01": "55",
                    "amount_D01": "0.08",
                    "salt_ratio_D01": "0.5",
                    "peak_D01": "30",
                    "speckle_sigma_D01": "0.25",
                    "blur_sigma_D01": "1.5",
                    "seed_D01": "99",
                },
                follow=True,
            )
        self.assertEqual(resp.status_code, 200)
        task = get_task("denoise")
        with Image.open(task.public_image("D01")) as im:
            self.assertEqual(im.size, (128, 128))
        manifest = data_prep.load_manifest()
        self.assertEqual(manifest["sources"]["D01"]["kind"], "gaussian")
        self.assertEqual(manifest["sources"]["D01"]["crop_size"], 128)
        self.assertTrue(
            Submission.objects.filter(task="denoise", image_key="D01", is_baseline=True).exists()
        )

        # 学生打开任务页应看到动态退化描述与带版本号的图片 URL
        self.client.force_login(self.student)
        page = self.client.get("/task/denoise/")
        self.assertContains(page, "合成高斯白噪声 σ=55/255")
        self.assertContains(page, "?w=thumb&amp;v=")
        self.assertContains(page, "1:1 原图查看")

        # 教师恢复默认并重生成
        self.client.force_login(self.teacher)
        with patch.object(params, "DEFAULT_SIDD_ROOT", str(self.sidd_root)):
            reset_resp = self.client.post(
                "/staff/degradation/",
                {"action": "reset"},
                follow=True,
            )
        self.assertEqual(reset_resp.status_code, 200)
        self.assertEqual(AppSetting.get().degradation_overrides, {})

    def test_staff_dashboard_renders_degradation_panel(self):
        self.client.force_login(self.teacher)
        with patch.object(params, "DEFAULT_SIDD_ROOT", str(self.sidd_root)):
            resp = self.client.get("/staff/")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "去噪退化算子与数据生成")
        self.assertContains(resp, "0001_MOCK_SCENE")
