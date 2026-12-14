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


def test_global_budget_throttles_every_key(clock):
    lim = LoginLimiter(clock=clock, global_free=20, global_interval=2)
    for i in range(20):
        assert lim.attempt(f"10.0.0.{i}") == 0
    assert 0 < lim.attempt("10.0.1.1") <= 2  # a fresh key is held back too
    clock.advance(2)
    assert lim.attempt("10.0.1.1") == 0  # never locked out: one per global interval
    assert lim.attempt("10.0.1.2") > 0
    clock.advance(901)
    assert lim.attempt("10.0.1.2") == 0


def test_key_count_is_capped(clock):
    lim = LoginLimiter(clock=clock, max_keys=3, global_free=1000)
    for ip in ("10.0.0.1", "10.0.0.2", "10.0.0.3"):
        assert lim.attempt(ip) == 0
    for i in range(5):
        assert lim.attempt(f"10.1.0.{i}") == 0
    assert len(lim._attempts) == 4  # three keys plus the shared overflow bucket
    assert lim.attempt("10.2.0.1") > 0  # the overflow bucket is throttled like a key
    assert lim.attempt("10.0.0.1") == 0  # known keys keep their own budget
