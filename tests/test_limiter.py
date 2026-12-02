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
