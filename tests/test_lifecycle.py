import unittest

from lizard import lifecycle as lc


class LifecycleTests(unittest.TestCase):
    def test_happy_path_transitions(self):
        path = [lc.INTENT, lc.SUBMITTED, lc.ACKNOWLEDGED, lc.FILLED, lc.OPEN,
                lc.EXIT_SUBMITTED, lc.CLOSED]
        for src, dst in zip(path, path[1:]):
            self.assertTrue(lc.can_transition(src, dst), f"{src}->{dst}")

    def test_rejected_and_unknown_are_reachable(self):
        self.assertTrue(lc.can_transition(lc.INTENT, lc.REJECTED))
        self.assertTrue(lc.can_transition(lc.SUBMITTED, lc.REJECTED))
        self.assertTrue(lc.can_transition(lc.ACKNOWLEDGED, lc.UNKNOWN))
        self.assertTrue(lc.can_transition(lc.UNKNOWN, lc.CLOSED))

    def test_terminal_states_go_nowhere(self):
        for terminal in (lc.CLOSED, lc.REJECTED):
            self.assertTrue(lc.is_terminal(terminal))
            for dst in (lc.OPEN, lc.CLOSED, lc.REJECTED, lc.SUBMITTED):
                self.assertFalse(lc.can_transition(terminal, dst))

    def test_cannot_skip_confirmation(self):
        # An exit cannot be booked on an order that was never filled.
        self.assertFalse(lc.can_transition(lc.INTENT, lc.CLOSED))
        self.assertFalse(lc.can_transition(lc.ACKNOWLEDGED, lc.CLOSED))

    def test_check_transition_raises(self):
        with self.assertRaises(lc.LifecycleError):
            lc.check_transition(lc.CLOSED, lc.OPEN)

    def test_client_ids_are_unique_and_delta_sized(self):
        ids = {lc.new_client_id("lz") for _ in range(500)}
        self.assertEqual(len(ids), 500)
        self.assertTrue(all(len(i) <= 32 and i.startswith("lz") for i in ids))


if __name__ == "__main__":
    unittest.main()
