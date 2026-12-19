"""`broken_among` is `broken` without walking every package: same answer, same first fault, for
upgrades added to a set that was valid."""
import random
import unittest

from src.requirements import broken, broken_among, reverse


class BrokenAmongTest(unittest.TestCase):
    def test_same_first_fault_as_broken_on_random_deployments(self):
        rng = random.Random(7)
        for _ in range(4000):
            names = [("lib", f"p{n}") for n in range(rng.randint(2, 9))]
            rng.shuffle(names)
            base = {name: (rng.randint(1, 4),) for name in names}
            needs = {}
            for name in names + [("lib", "ghost")]:
                for version in range(1, 6):
                    wanted = []
                    for _n in range(rng.randint(0, 3)):
                        required = rng.choice(names + [("lib", "ghost")])
                        low = (rng.randint(1, 5),) if rng.random() < 0.7 else None
                        high = (rng.randint(2, 7),) if rng.random() < 0.7 else None
                        wanted.append((required, low, high))
                    if wanted:
                        needs[(name, (version,))] = tuple(wanted)
            order = {name: at for at, name in enumerate(base)}
            planned = {}                       # an upgrade set that is valid, as the planner keeps it
            for name in rng.sample(names, rng.randint(0, len(names))):
                trial = {**planned, name: (rng.randint(1, 5),)}
                if broken(needs, {**base, **trial}, set(trial)) is None:
                    planned = trial
            fresh = {name: (rng.randint(1, 5),) for name in rng.sample(names, rng.randint(0, min(3, len(names))))
                     if name not in planned}
            running = {**base, **planned, **fresh}
            holders = reverse(needs, {**base, **planned})   # the planner keeps this up to date
            moved = set(planned) | set(fresh)
            self.assertEqual(broken_among(needs, running, moved, fresh, order, holders),
                             broken(needs, running, moved))


if __name__ == "__main__":
    unittest.main()
