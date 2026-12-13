import unittest

from chart_clean import build_chart_title


class ChartTitleTests(unittest.TestCase):
    def _result(self, **overrides):
        base = {
            "pattern": "Falling Wedge",
            "timeframe": "1",
            "geometry": {},
            "detection": {"detected": True},
            "final_score": 82,
        }
        base.update(overrides)
        return base

    def test_title_header_contains_the_signal_timeframe(self):
        title = build_chart_title("1000NEIROCTOUSDT", self._result())

        header = title.splitlines()[0]
        self.assertIn("1000NEIROCTOUSDT", header)
        self.assertIn("1м", header)

    def test_title_header_uses_russian_compact_rendering_for_other_timeframes(self):
        title = build_chart_title("BTCUSDT", self._result(timeframe="5"))

        self.assertEqual(title.splitlines()[0], "BTCUSDT · 5м")

    def test_title_falls_back_to_bare_symbol_without_a_timeframe(self):
        result = self._result()
        del result["timeframe"]

        title = build_chart_title("BTCUSDT", result)

        self.assertEqual(title.splitlines()[0], "BTCUSDT")

    def test_title_falls_back_to_bare_symbol_without_a_result(self):
        self.assertEqual(build_chart_title("BTCUSDT", None), "BTCUSDT")

    def test_wedge_header_uses_approved_format(self):
        for pattern, name in (
            ("Falling Wedge", "↘ Нисходящий клин"),
            ("Rising Wedge", "↗ Восходящий клин"),
        ):
            with self.subTest(pattern=pattern):
                title = build_chart_title(
                    "BTCUSDT",
                    self._result(pattern=pattern, timeframe="5",
                                 potential={"signed_percent": -2.69}),
                )
                self.assertEqual(title.splitlines(), [
                    "BTCUSDT · 5м",
                    name,
                    "Потенциал: -2.69%",
                    "Тип клина: не определено",
                    "КАЧЕСТВО СТРУКТУРЫ: 82/100",
                ])

    def test_wedge_arrow_describes_geometry_not_breakout_direction(self):
        """A Falling Wedge is always ↘ / Rising Wedge always ↗, regardless
        of which way it eventually breaks out (owner format 2026-09-23)."""
        for pattern, arrow in (("Falling Wedge", "↘"), ("Rising Wedge", "↗")):
            with self.subTest(pattern=pattern):
                title = build_chart_title(
                    "BTCUSDT", self._result(pattern=pattern),
                )
                self.assertTrue(title.splitlines()[1].startswith(arrow))

    def test_flat_triangle_header_preserves_targeting_side(self):
        for pattern, expected, potential in (
            ("Ascending Triangle", "↑ Поджатие", 2.29),
            ("Descending Triangle", "↓ Поджатие", -2.29),
        ):
            for direction in ("WAIT", "LONG", "SHORT"):
                with self.subTest(pattern=pattern, direction=direction):
                    title = build_chart_title("BTCUSDT", self._result(
                        pattern=pattern, timeframe="5",
                        confirmation={"direction": direction},
                        potential={"signed_percent": potential},
                    ))
                    self.assertEqual(title.splitlines(), [
                        "BTCUSDT · 5м", expected,
                        f"Потенциал: {potential:+.2f}%",
                        "КАЧЕСТВО СТРУКТУРЫ: 82/100",
                    ])

    def test_triangle_has_no_wedge_type_line(self):
        title = build_chart_title(
            "BTCUSDT", self._result(pattern="Triangle Compression", timeframe="5")
        )
        self.assertEqual(title.splitlines(), [
            "BTCUSDT · 5м",
            "Треугольник",
            "Потенциал: РАСЧЁТ НЕДОСТУПЕН",
            "КАЧЕСТВО СТРУКТУРЫ: 82/100",
        ])

    def test_triangle_potential_renders_as_symmetric_percent(self):
        title = build_chart_title(
            "BTCUSDT",
            self._result(
                pattern="Triangle Compression",
                timeframe="5",
                potential={
                    "percent": 4.28,
                    "signed_percent": None,
                    "direction": "SYMMETRIC",
                    "method": "STRUCTURE_START_WIDTH",
                },
            ),
        )
        self.assertEqual(title.splitlines(), [
            "BTCUSDT · 5м",
            "Треугольник",
            "Потенциал: ±4.28%",
            "КАЧЕСТВО СТРУКТУРЫ: 82/100",
        ])


if __name__ == "__main__":
    unittest.main()
