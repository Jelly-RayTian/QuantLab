import unittest
from quantlab.fast import Monitor


class FastTests(unittest.TestCase):
    def setUp(self):
        self.m = Monitor()

    def tick(self,t,qty=5):
        self.m.tick('BTC', t, [(99,qty)], [(100,1)])
        return self.m.snapshot()['BTC']['results'][0]

    def test_delay_cost_and_close(self):
        self.assertTrue(self.tick(0)['pending'])
        self.assertFalse(self.tick(.05)['open'])
        self.assertTrue(self.tick(.11)['open'])
        self.assertTrue(self.tick(2.12)['pending'])
        final = self.tick(2.23)
        self.assertEqual(final['closed'],1)
        self.assertAlmostEqual(final['net'],-1-199*.008)
        self.assertAlmostEqual(final['latency_ms'],110)

    def test_gap_does_not_make_a_fill(self):
        self.tick(0)
        self.tick(.11)
        state = self.tick(4,1)
        self.assertEqual(state['interrupted'],1)
        self.assertEqual(state['closed'],0)
        self.assertEqual(state['net'],0)

    def test_disconnect_drops_pending(self):
        self.tick(0)
        self.m.reset()
        self.assertFalse(self.tick(1,1)['open'])
        self.assertEqual(self.m.snapshot()['ETH']['events'],0)
