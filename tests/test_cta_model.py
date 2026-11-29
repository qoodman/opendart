import unittest

import cta_model as cm


def path(n, drift, noise=0.01):
    p = [100.0]
    for i in range(n):
        p.append(p[-1] * (1 + drift + (noise if i % 2 else -noise)))
    return p


class T(unittest.TestCase):
    def test_uptrend_long(self):
        p = path(300, 0.002)
        sg, n = cm.signal(p)
        self.assertEqual((sg, n), (1.0, 4))
        self.assertGreater(cm.exposure(p), 0)

    def test_downtrend_short(self):
        self.assertLess(cm.exposure(path(300, -0.002)), 0)

    def test_leverage_cap(self):
        self.assertLessEqual(cm.exposure(path(300, 0.002, 0.0005)), cm.MAX_LEV)

    def test_triggers_distance(self):
        p = path(300, 0.002)
        t = {w: (base, dist) for w, base, dist, _ in cm.triggers(p)}
        self.assertAlmostEqual(t[21][0], p[-22])
        self.assertLess(t[21][1], 0)          # 상승장에서는 뒤집히는 가격이 현재가보다 아래

    def test_short_history(self):
        self.assertIsNone(cm.analyze(["d"] * 30, [100.0] * 30))
        self.assertEqual(cm.signal([100.0] * 10), (None, 0))


if __name__ == "__main__":
    unittest.main()
