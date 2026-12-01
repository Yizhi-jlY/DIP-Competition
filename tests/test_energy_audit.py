"""防作弊像素能量与像素值和对比测试。"""
from __future__ import annotations

import io

import numpy as np
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from PIL import Image

from competition.config import get_task
from competition.metrics import energy
from competition.models import AppSetting, Profile, Submission
from competition.services import export as export_service
from tests.utils import Workspace


def _png_bytes(arr: np.ndarray) -> bytes:
    buf = io.BytesIO()
    Image.fromarray(arr, "RGB").save(buf, format="PNG")
    return buf.getvalue()


class EnergyMetricUnitTests(TestCase):
    def test_pixel_stats_and_anomaly_modes(self):
        arr = np.full((4, 4, 3), 100, dtype=np.uint8)
        s, e = energy.pixel_stats(arr)
        self.assertEqual(s, 4800.0)
        self.assertEqual(e, 480000.0)

        stats = {"energy_err_pct": 6.0, "sum_err_pct": 2.0}
        self.assertTrue(energy.is_energy_anomaly(stats, 5.0, "energy"))
        self.assertFalse(energy.is_energy_anomaly(stats, 5.0, "sum"))
        self.assertTrue(energy.is_energy_anomaly(stats, 5.0, "both"))


class EnergyAuditIntegrationTests(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.ws = Workspace()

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
            real_name="李四",
            contest_code="S001",
            must_change_password=False,
        )

    def test_upload_records_three_image_energy_and_flags_cheating(self):
        task = get_task("denoise")
        gt = np.asarray(Image.open(task.ground_truth("D01")))
        # 故意构造整体亮度严重偏移的图像（模拟大模型重绘导致的能量漂移）
        cheated = np.clip(gt.astype(int) + 60, 0, 255).astype(np.uint8)

        self.client.force_login(self.student)
        resp = self.client.post(
            "/task/denoise/",
            {
                "image_key": "D01",
                "file": SimpleUploadedFile("ai.png", _png_bytes(cheated), content_type="image/png"),
            },
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        sub = Submission.objects.get(student=self.student, task="denoise", image_key="D01")
        sub.is_final = True
        sub.save(update_fields=["is_final"])

        for key in (
            "sum_gt", "sum_noisy", "sum_out",
            "energy_gt", "energy_noisy", "energy_out",
            "sum_err_pct", "energy_err_pct",
        ):
            self.assertIn(key, sub.energy_stats)
        self.assertGreater(sub.energy_stats["energy_err_pct"], 5.0)

        # 教师面板应显示疑似异常，导出 CSV 应带预警列
        self.client.force_login(self.teacher)
        staff_resp = self.client.get("/staff/")
        self.assertEqual(staff_resp.status_code, 200)
        self.assertContains(staff_resp, "防作弊检测 · 像素能量与像素值和对比")
        self.assertContains(staff_resp, "疑似异常 1 份")
        self.assertContains(staff_resp, "S001")

        csv_text = export_service.scores_csv()
        self.assertIn("D01_能量误差%", csv_text)
        self.assertIn("D01_像素和误差%", csv_text)
        self.assertIn("疑似异常(D01)", csv_text)

    def test_staff_energy_endpoint_updates_threshold_and_recomputes(self):
        task = get_task("denoise")
        gt = np.asarray(Image.open(task.ground_truth("D01")))
        self.client.force_login(self.student)
        self.client.post(
            "/task/denoise/",
            {
                "image_key": "D01",
                "file": SimpleUploadedFile("ok.png", _png_bytes(gt), content_type="image/png"),
            },
        )
        sub = Submission.objects.get(student=self.student, task="denoise")
        Submission.objects.filter(pk=sub.pk).update(energy_stats={})

        self.client.force_login(self.teacher)
        res = self.client.post(
            "/staff/energy/",
            {
                "action": "recompute",
                "energy_threshold_pct": "3.5",
                "energy_check_mode": "both",
            },
            follow=True,
        )
        self.assertEqual(res.status_code, 200)
        setting = AppSetting.get()
        self.assertEqual(setting.energy_threshold_pct, 3.5)
        self.assertEqual(setting.energy_check_mode, "both")
        sub.refresh_from_db()
        self.assertEqual(sub.energy_stats["energy_err_pct"], 0.0)
