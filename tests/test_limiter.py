from sword.web.limiter import LoginLimiter


def fail_n(lim, key, n):
    for _ in range(n):
        assert lim.retry_after(key) == 0
        lim.failed(key)


def test_five_free_then_one_per_30s(clock):
    lim = LoginLimiter(clock=clock)
    fail_n(lim, "ip", 5)
    assert 29 < lim.retry_after("ip") <= 30
    clock.advance(30)
    assert lim.retry_after("ip") == 0  # never blocked for good


def test_failure_while_throttled_restarts_wait(clock):
    lim = LoginLimiter(clock=clock)
    fail_n(lim, "ip", 5)
    clock.advance(30)
    lim.failed("ip")
    assert 29 < lim.retry_after("ip") <= 30
    clock.advance(10)
    assert 19 < lim.retry_after("ip") <= 20


def test_window_forgets_old_failures(clock):
    lim = LoginLimiter(clock=clock)
    fail_n(lim, "ip", 5)
    clock.advance(901)
    assert lim.retry_after("ip") == 0


def test_success_clears(clock):
    lim = LoginLimiter(clock=clock)
    fail_n(lim, "ip", 5)
    lim.succeeded("ip")
    assert lim.retry_after("ip") == 0


def test_keys_are_independent(clock):
    lim = LoginLimiter(clock=clock)
    fail_n(lim, "a", 5)
    assert lim.retry_after("a") > 0
    assert lim.retry_after("b") == 0


def test_idle_keys_are_pruned(clock):
    lim = LoginLimiter(clock=clock)
    lim.failed("a")
    lim.failed("b")
    clock.advance(901)
    lim.retry_after("c")
    assert lim._failures == {}


def test_only_one_attempt_let_through_per_interval(clock):
    lim = LoginLimiter(clock=clock)
    fail_n(lim, "ip", 5)
    clock.advance(30)
    assert lim.retry_after("ip") == 0
    assert lim.retry_after("ip") > 29  # no failed() in between: concurrent request is held back
    clock.advance(30)
    assert lim.retry_after("ip") == 0
