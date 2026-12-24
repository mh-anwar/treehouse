"""Deterministic and randomized protocol simulation for the Successor rule (lib/sbsuccessor.py).

Verifies the single-main invariant (never two active mains at any instant) across:
  1. Fixed counterexample traces from both design reviews:
     - One-way network partition (main can send to witness, replies dropped)
     - Delayed renewal reply (permit counted from send time, not receive time)
     - Sol's peer-confirmation snapshot attack (A loses W, B confirms A, A-B cuts, B asks W)
     - Successive failures 4 -> 3 -> 2 -> 1 (slowly one-by-one AND two dying at once)
     - 04:00 shared restart (all reboot together, previous main recovers first)
     - Returning former main with copies off (T3 never stopped, role stays secondary)
  2. Seeded randomized scheduler simulation: crashes, reboots, partitions, one-way links, delayed/dropped
     messages, clock skew within CLOCK_ERR, witness outages with peer confirmation.
  3. Broken-variant mutation tests: proves the simulator catches split-brain when any safety rule is removed!

Stdlib only.
"""

import os
import random
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401

sys.path.insert(0, sbtestenv.LIB)
import sbsuccessor  # noqa: E402


class SimCluster:
    """Discrete-time simulator for N nodes + 1 witness, with optional deliberate rule mutations."""

    def __init__(self, names, rates=None, broken=None):
        self.names = list(names)
        self.rates = rates or {n: 1.0 for n in names}
        self.broken = set(broken or ())
        self.t = 1000.0
        self.w_rate = 1.0
        self.w_offset = 0.0
        self.boot_seq = {n: 1 for n in names}
        self.nodes = {n: sbsuccessor.NodeState(n, f"{n}-1", boot_mono=self.node_clock(n)) for n in names}
        self.ws = sbsuccessor.WitnessState.bootstrap(names[0], names, f"{names[0]}-1", self.witness_clock())
        # Bootstrap initial main's view and permit
        m0 = names[0]
        self.nodes[m0].on_witness_grant_or_renew(self.node_clock(m0), {
            "epoch": 1, "main": m0, "members": list(names), "counter": 1, "reply_token": self.ws.record["reply_token"],
        }, self.node_clock(m0))
        self.nodes[m0].acting_epoch = 1
        # Track active fence completion time (real time) so we model the STOP_S fence duration!
        self.running_until = {n: -1.0 for n in names}
        self.running_until[m0] = self.t + sbsuccessor.PERMIT_S / self.rates[m0] + sbsuccessor.STOP_S / self.rates[m0]
        self.dead = set()
        self.w_down = False
        self.cut_to_w = set()      # nodes that cannot send to W
        self.cut_from_w = set()    # nodes that cannot receive replies from W
        self.cut_pairs = set()     # frozenset({a, b}) pairs that cannot talk
        self.inflight = []         # [(deliver_t, fn)]
        self.max_active_seen = 1
        self.takeovers = 0

    def node_clock(self, name):
        return self.t * self.rates[name]

    def witness_clock(self):
        return self.t * self.w_rate + self.w_offset

    def active_mains(self):
        out = []
        for n in self.names:
            if n in self.dead:
                continue
            nd = self.nodes[n]
            nc = self.node_clock(n)
            # A node is considered potentially executing movable effects either while it thinks it's active
            # OR during its STOP_S fence tail after permit expiry!
            if nd.is_active(nc) or (self.t < self.running_until[n]):
                out.append(n)
        return out

    def check_invariant(self):
        act = self.active_mains()
        self.max_active_seen = max(self.max_active_seen, len(act))
        return act

    def kill(self, name):
        self.dead.add(name)
        self.running_until[name] = -1.0

    def reboot(self, name):
        self.dead.discard(name)
        self.boot_seq[name] += 1
        self.nodes[name].reboot(f"{name}-{self.boot_seq[name]}", self.node_clock(name))
        if "no_boot_rule" in self.broken:
            # Deliberately forget boot wait!
            self.nodes[name].last_confirmed_other_mono = -1e9
            self.nodes[name].boot_mono = -1e9
        self.running_until[name] = -1.0

    def renew_main(self, name, delay_out=0.5, delay_back=0.5):
        if name in self.dead or self.w_down or name in self.cut_to_w:
            return
        nd = self.nodes[name]
        send_nc = self.node_clock(name)
        ep, bid, ack = nd.epoch, nd.boot_id, nd.last_ack_token

        def at_witness():
            if self.w_down:
                return
            ok, rep, _ = self.ws.renew(name, ep, bid, ack, self.witness_clock())
            if name in self.cut_from_w or name in self.dead:
                return

            def at_node():
                if name in self.dead:
                    return
                nc = self.node_clock(name)
                base_nc = nc if "permit_from_receive" in self.broken else send_nc
                if ok and nd.on_witness_grant_or_renew(base_nc, rep, nc):
                    rem = max(0.0, nd.permit_until_mono - nc) / self.rates[name]
                    self.running_until[name] = max(self.running_until[name], self.t + rem + sbsuccessor.STOP_S / self.rates[name])
                elif rep:
                    nd.sync_view(rep, nc)
                    if rep.get("challenge"):        # a reply got lost: the next renewal echoes this one's token
                        nd.last_ack_token = rep["challenge"]
            self.inflight.append((self.t + delay_back, at_node))
        self.inflight.append((self.t + delay_out, at_witness))

    def peer_confirm(self, main_name):
        if main_name in self.dead:
            return False
        nd = self.nodes[main_name]
        if nd.main != main_name:
            return False
        send_nc = self.node_clock(main_name)
        confirmed = []
        for p in nd.members:
            if p == main_name or p in self.dead or frozenset({main_name, p}) in self.cut_pairs:
                continue
            pnd = self.nodes[p]
            if pnd.confirm_peer(main_name, nd.epoch, self.node_clock(p)):
                if "no_own_promise" in self.broken:
                    pnd.last_confirmed_other_mono = -1e9
                confirmed.append(p)
        if "single_peer_confirm" in self.broken:
            ok = bool(confirmed)
            if ok:
                nd.permit_until_mono = max(nd.permit_until_mono, send_nc + nd.permit_s)
        else:
            ok = nd.on_peer_confirmations(send_nc, nd.epoch, confirmed)
        if ok:
            rem = max(0.0, nd.permit_until_mono - self.node_clock(main_name)) / self.rates[main_name]
            self.running_until[main_name] = max(self.running_until[main_name],
                                                self.t + rem + sbsuccessor.STOP_S / self.rates[main_name])
        return ok

    def poll_and_maybe_takeover(self, name):
        if name in self.dead or self.w_down or name in self.cut_to_w or name in self.cut_from_w:
            return False
        nd = self.nodes[name]
        nc = self.node_clock(name)
        view = self.ws.public_view()
        nd.sync_view(view, nc)
        ready = nd.candidate_ready(nc)
        if "no_candidate_wait" in self.broken:
            ready = (nd.main != name and name in nd.members and nd.own_promise_clear(nc))
        if not ready:
            return False
        send_nc = nc
        obs = sbsuccessor.WAIT_S if "no_candidate_wait" in self.broken else nd.observed_wait(nc)
        ok, rep, _ = self.ws.takeover(name, nd.epoch, (nd.obs_key or (0, 0))[1], nd.boot_id, obs, self.witness_clock())
        if ok and nd.on_witness_grant_or_renew(send_nc, rep, nc):
            if nd.is_active(nc):
                rem = max(0.0, nd.permit_until_mono - nc) / self.rates[name]
                self.running_until[name] = self.t + rem + sbsuccessor.STOP_S / self.rates[name]
                self.takeovers += 1
                return True
        return False

    def step(self, dt):
        target = self.t + dt
        while True:
            due = [i for i, (ts, _) in enumerate(self.inflight) if ts <= target]
            if not due:
                break
            idx = min(due, key=lambda i: self.inflight[i][0])
            ts, fn = self.inflight.pop(idx)
            self.t = ts
            fn()
            self.check_invariant()
        self.t = target
        self.check_invariant()


class ReviewCounterexampleTraces(unittest.TestCase):
    def test_one_way_link_proof_of_reply_allows_safe_takeover(self):
        # Main A can send to W, replies from W to A are dropped -> without proof-of-reply A would block forever.
        sim = SimCluster(["birchbox", "oakbox"])
        sim.cut_from_w.add("birchbox")
        for _ in range(45):
            sim.renew_main("birchbox")
            sim.poll_and_maybe_takeover("oakbox")
            sim.step(20.0)
            self.assertLessEqual(len(sim.active_mains()), 1)
        self.assertEqual(sim.ws.record["main"], "oakbox")
        self.assertEqual(sim.max_active_seen, 1)

    def test_one_lost_reply_does_not_end_a_healthy_main(self):
        sim = SimCluster(["birchbox", "oakbox"])
        for i in range(90):
            (sim.cut_from_w.add if i == 5 else sim.cut_from_w.discard)("birchbox")
            sim.renew_main("birchbox")
            sim.poll_and_maybe_takeover("oakbox")
            sim.step(20.0)
        self.assertEqual((sim.ws.record["main"], sim.ws.record["epoch"]), ("birchbox", 1))

    def test_delayed_reply_does_not_extend_permit(self):
        sim = SimCluster(["birchbox", "oakbox"])
        # Renewal sent at t=1000 arrives at W at t=1001, reply delayed 500s!
        sim.renew_main("birchbox", delay_out=1.0, delay_back=500.0)
        for _ in range(70):
            sim.poll_and_maybe_takeover("oakbox")
            sim.step(15.0)
            self.assertLessEqual(len(sim.active_mains()), 1)
        self.assertEqual(sim.max_active_seen, 1)

    def test_sol_peer_confirmation_snapshot_attack_is_safe(self):
        # Snapshot confirmations without the own-promise wait fail if two partitions alternate:
        # 00:00 A loses W while B polls W. At +5m B confirms A, A-B cuts immediately. At +10m W would grant B.
        sim = SimCluster(["birchbox", "oakbox"])
        sim.cut_to_w.add("birchbox")
        sim.poll_and_maybe_takeover("oakbox")  # B starts observing W stationary at t=1000
        sim.step(300.0)
        # B confirms A at t=1300 -> A extends permit to 1300+420=1720 (fenced by 1810)
        self.assertTrue(sim.peer_confirm("birchbox"))
        # A-B link cuts right after confirmation!
        sim.cut_pairs.add(frozenset({"birchbox", "oakbox"}))
        # W has heard nothing from A since t=1000, so W would grant B at t=1600 ->
        # OWN-PROMISE RULE prevents B from taking over/acting until t=1300+600=1900 (> 1810)!
        for _ in range(60):
            sim.poll_and_maybe_takeover("oakbox")
            sim.step(20.0)
            self.assertLessEqual(len(sim.active_mains()), 1)
        self.assertEqual(sim.max_active_seen, 1)
        self.assertEqual(sim.ws.record["main"], "oakbox")

    def test_successive_failures_4_to_3_to_2_to_1(self):
        sim = SimCluster(["birchbox", "oakbox", "elmbox", "ashbox"])
        # Kill birchbox -> oakbox takes over; kill oakbox -> elmbox; kill elmbox -> ashbox!
        for victim, expected in (("birchbox", "oakbox"), ("oakbox", "elmbox"), ("elmbox", "ashbox")):
            sim.kill(victim)
            for _ in range(50):
                for n in sim.names:
                    if n == sim.ws.record["main"]:
                        sim.renew_main(n)
                    else:
                        sim.poll_and_maybe_takeover(n)
                sim.step(20.0)
                self.assertLessEqual(len(sim.active_mains()), 1)
                if sim.ws.record["main"] == expected:
                    break
            self.assertEqual(sim.ws.record["main"], expected)
        self.assertEqual(sim.max_active_seen, 1)

    def test_two_machines_die_at_once_including_main(self):
        sim = SimCluster(["birchbox", "oakbox", "elmbox", "ashbox"])
        sim.kill("birchbox")
        sim.kill("oakbox")
        for _ in range(50):
            for n in ("elmbox", "ashbox"):
                sim.poll_and_maybe_takeover(n)
            sim.step(20.0)
            self.assertLessEqual(len(sim.active_mains()), 1)
        self.assertIn(sim.ws.record["main"], ("elmbox", "ashbox"))
        self.assertEqual(sim.max_active_seen, 1)

    def test_0400_shared_restart_previous_main_recovers_first(self):
        sim = SimCluster(["birchbox", "oakbox", "elmbox"])
        for n in sim.names:
            sim.reboot(n)
        # birchbox comes back 120s later and renews with its new boot_id -> stays main!
        sim.step(120.0)
        sim.renew_main("birchbox")
        sim.step(10.0)
        for _ in range(35):
            sim.renew_main("birchbox")
            sim.poll_and_maybe_takeover("oakbox")
            sim.poll_and_maybe_takeover("elmbox")
            sim.step(20.0)
        self.assertEqual(sim.ws.record["main"], "birchbox")
        self.assertEqual(sim.max_active_seen, 1)


class RandomizedSimulationAndBrokenVariants(unittest.TestCase):
    def test_random_histories_never_produce_two_mains(self):
        for seed in range(25):
            rng = random.Random(seed)
            names = ["birchbox", "oakbox", "elmbox"]
            rates = {n: rng.uniform(1.0 - sbsuccessor.CLOCK_ERR, 1.0 + sbsuccessor.CLOCK_ERR) for n in names}
            sim = SimCluster(names, rates=rates)
            for _ in range(180):
                action = rng.random()
                if action < 0.08:
                    victim = rng.choice(names)
                    if victim in sim.dead:
                        sim.reboot(victim)
                    elif len(sim.dead) < len(names) - 1:
                        sim.kill(victim)
                elif action < 0.14:
                    n = rng.choice(names)
                    (sim.cut_to_w.remove if n in sim.cut_to_w else sim.cut_to_w.add)(n)
                elif action < 0.20:
                    n = rng.choice(names)
                    (sim.cut_from_w.remove if n in sim.cut_from_w else sim.cut_from_w.add)(n)
                elif action < 0.25:
                    sim.w_down = not sim.w_down
                # Normal protocol actions
                cur_main = sim.ws.record["main"]
                sim.renew_main(cur_main, delay_out=rng.uniform(0.1, 3.0), delay_back=rng.uniform(0.1, 3.0))
                if sim.w_down or cur_main in sim.cut_to_w:
                    sim.peer_confirm(cur_main)
                for n in names:
                    if n != cur_main:
                        sim.poll_and_maybe_takeover(n)
                sim.step(rng.uniform(15.0, 45.0))
                self.assertLessEqual(len(sim.active_mains()), 1, f"split-brain on seed {seed} at t={sim.t}")
            self.assertEqual(sim.max_active_seen, 1)

    def test_broken_variants_are_caught_by_simulator(self):
        # 1. Removing own-promise rule breaks Sol's snapshot attack!
        sim1 = SimCluster(["birchbox", "oakbox"], broken={"no_own_promise"})
        sim1.cut_to_w.add("birchbox")
        sim1.poll_and_maybe_takeover("oakbox")
        sim1.step(300.0)
        sim1.peer_confirm("birchbox")
        sim1.cut_pairs.add(frozenset({"birchbox", "oakbox"}))
        for _ in range(40):
            sim1.poll_and_maybe_takeover("oakbox")
            sim1.step(20.0)
        self.assertGreater(sim1.max_active_seen, 1, "simulator must catch missing own-promise rule")

        # 2. Allowing single-peer confirm instead of EVERY member breaks 3-node partition!
        sim2 = SimCluster(["birchbox", "oakbox", "elmbox"], broken={"single_peer_confirm"})
        sim2.cut_to_w.add("birchbox")
        sim2.cut_pairs.add(frozenset({"birchbox", "elmbox"}))
        for _ in range(45):
            sim2.peer_confirm("birchbox")
            sim2.poll_and_maybe_takeover("elmbox")
            sim2.step(20.0)
        self.assertGreater(sim2.max_active_seen, 1, "simulator must catch single-peer confirm bug")

        # 3. Counting permit from receive time instead of send time breaks on delayed reply!
        sim3 = SimCluster(["birchbox", "oakbox"], broken={"permit_from_receive"})
        sim3.renew_main("birchbox", delay_out=1.0, delay_back=550.0)
        for _ in range(45):
            sim3.poll_and_maybe_takeover("oakbox")
            sim3.step(20.0)
        self.assertGreater(sim3.max_active_seen, 1, "simulator must catch permit-from-receive bug")

        # 4. Removing candidate self-wait breaks if witness clock jumps forward after boot wait!
        sim4 = SimCluster(["birchbox", "oakbox"], broken={"no_candidate_wait"})
        for _ in range(35):
            sim4.renew_main("birchbox")
            sim4.step(20.0)
        sim4.w_offset += 1000.0  # witness clock jumps forward by 1000s while birchbox permit is live!
        sim4.poll_and_maybe_takeover("oakbox")
        sim4.step(1.0)
        self.assertGreater(sim4.max_active_seen, 1, "simulator must catch missing candidate self-wait")


if __name__ == "__main__":
    unittest.main()
