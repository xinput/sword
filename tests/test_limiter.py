from sword.web.limiter import LoginLimiter


def attempt_n(lim, key, n):
    for _ in range(n):
        assert lim.attempt(key) == 0


def test_five_free_then_one_per_30s(clock):
    lim = LoginLimiter(clock=clock)
    attempt_n(lim, "ip", 5)
    assert 29 < lim.attempt("ip") <= 30
    clock.advance(30)
    assert lim.attempt("ip") == 0  # never blocked for good


def test_attempt_is_counted_before_the_outcome_is_known(clock):
    lim = LoginLimiter(clock=clock)
    attempt_n(lim, "ip", 5)  # no failure reported: the attempts themselves count
    assert lim.attempt("ip") > 0


def test_attempt_while_throttled_restarts_wait(clock):
    lim = LoginLimiter(clock=clock)
    attempt_n(lim, "ip", 5)
    clock.advance(30)
    assert lim.attempt("ip") == 0
    assert 29 < lim.attempt("ip") <= 30
    clock.advance(10)
    assert 19 < lim.attempt("ip") <= 20


def test_refused_attempts_do_not_extend_the_wait(clock):
    lim = LoginLimiter(clock=clock)
    attempt_n(lim, "ip", 5)
    for _ in range(10):
        clock.advance(1)
        assert lim.attempt("ip") > 0
    clock.advance(20)
    assert lim.attempt("ip") == 0


def test_window_forgets_old_attempts(clock):
    lim = LoginLimiter(clock=clock)
    attempt_n(lim, "ip", 5)
    clock.advance(901)
    assert lim.attempt("ip") == 0


def test_success_clears(clock):
    lim = LoginLimiter(clock=clock)
    attempt_n(lim, "ip", 5)
    lim.succeeded("ip")
    attempt_n(lim, "ip", 5)


def test_keys_are_independent(clock):
    lim = LoginLimiter(clock=clock)
    attempt_n(lim, "a", 5)
    assert lim.attempt("a") > 0
    assert lim.attempt("b") == 0


def test_idle_keys_are_pruned(clock):
    lim = LoginLimiter(clock=clock)
    lim.attempt("a")
    lim.attempt("b")
    clock.advance(901)
    lim.succeeded("c")
    assert lim._attempts == {}


def test_only_one_attempt_let_through_per_interval(clock):
    lim = LoginLimiter(clock=clock)
    attempt_n(lim, "ip", 5)
    clock.advance(30)
    assert lim.attempt("ip") == 0
    assert lim.attempt("ip") > 29  # a concurrent request is held back
    clock.advance(30)
    assert lim.attempt("ip") == 0


def test_ipv6_counts_per_64(clock):
    lim = LoginLimiter(clock=clock)
    for i in range(5):
        assert lim.attempt(f"2001:db8:1:2::{i + 1}") == 0
    assert lim.attempt("2001:db8:1:2:ffff::9") > 0  # same /64, rotated address
    assert lim.attempt("2001:db8:1:3::1") == 0  # another /64
    lim.succeeded("2001:db8:1:2::77")
    assert lim.attempt("2001:db8:1:2::1") == 0


def test_ipv4_and_mapped_ipv4_share_a_key(clock):
    lim = LoginLimiter(clock=clock)
    attempt_n(lim, "192.0.2.1", 5)
    assert lim.attempt("::ffff:192.0.2.1") > 0
    assert lim.attempt("192.0.2.2") == 0


def test_global_budget_shares_the_rate_among_failing_keys(clock):
    lim = LoginLimiter(clock=clock, global_free=20, global_interval=2)
    for i in range(10):
        attempt_n(lim, f"10.0.0.{i}", 2)  # 20 attempts from 10 keys: global pressure
    # a failing key now waits its fair share: global interval times the number of failing keys
    assert 19 < lim.attempt("10.0.0.0") <= 20
    clock.advance(20)
    assert lim.attempt("10.0.0.0") == 0  # never locked out
    assert lim.attempt("10.0.0.0") > 0
    clock.advance(901)
    attempt_n(lim, "10.0.0.0", 2)  # the window forgets the pressure


def test_clean_key_skips_the_global_gate(clock):
    lim = LoginLimiter(clock=clock, global_free=20, global_interval=2)
    for i in range(20):
        assert lim.attempt(f"10.0.0.{i}") == 0
    assert lim.attempt("10.0.1.1") == 0  # nothing failed from this key recently
    assert lim.attempt("10.0.1.1") > 0  # now it has failed once: it takes its share like the others


def test_trusted_key_skips_the_global_gate(clock):
    lim = LoginLimiter(clock=clock, global_free=20, global_interval=2)
    lim.attempt("192.0.2.7")
    lim.succeeded("192.0.2.7")
    for i in range(20):
        assert lim.attempt(f"10.0.0.{i}") == 0
    attempt_n(lim, "192.0.2.7", 5)  # typos from where the admin logged in before: only the per-key budget
    assert lim.attempt("192.0.2.7") > 29


def test_distributed_attack_does_not_starve_the_admin(clock):
    """25 IPv6 /64s poll every 0.1 s for 15 minutes; the admin, on another address, tries every 5 s."""
    lim = LoginLimiter(clock=clock)
    attackers = [f"2001:db8:0:{i:x}::1" for i in range(25)]
    admin_ok = admin_tries = guesses = 0
    for tick in range(9000):
        for key in attackers:
            guesses += lim.attempt(key) == 0
        if tick % 50 == 0:
            admin_tries += 1
            if lim.attempt("192.0.2.7") == 0:
                admin_ok += 1
                lim.succeeded("192.0.2.7")
        clock.advance(0.1)
    assert admin_ok == admin_tries
    assert guesses < 25 * 5 + 900 / 2 + 25  # the attackers together stay near one guess per global interval


def test_admin_with_a_typo_gets_through_during_an_attack(clock):
    lim = LoginLimiter(clock=clock)
    attackers = [f"2001:db8:0:{i:x}::1" for i in range(25)]
    for _ in range(100):  # the attack is under way: global pressure
        for key in attackers:
            lim.attempt(key)
        clock.advance(0.1)
    assert lim.attempt("192.0.2.7") == 0  # first try (clean key) goes ahead, but the password was mistyped
    waited = 0.0
    while lim.attempt("192.0.2.7") > 0:
        for key in attackers:
            lim.attempt(key)
        clock.advance(0.1)
        waited += 0.1
    assert waited <= 2 * 26 + 1  # its fair share of the global rate, not a lottery against the attackers


def test_key_count_is_capped_by_evicting_least_failed_keys(clock):
    lim = LoginLimiter(clock=clock, max_keys=3, global_free=1000)
    attempt_n(lim, "10.0.0.1", 5)
    attempt_n(lim, "10.0.0.2", 2)
    attempt_n(lim, "10.0.0.3", 1)
    clock.advance(1)
    for i in range(5):
        assert lim.attempt(f"10.1.0.{i}") == 0  # every new client gets a budget of its own
    assert len(lim._attempts) == 3
    assert "10.0.0.1" in lim._attempts and "10.0.0.2" in lim._attempts  # the most failed keys are kept
    assert lim.attempt("10.0.0.1") > 0  # and stay throttled
