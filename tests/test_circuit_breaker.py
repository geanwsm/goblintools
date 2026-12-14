from goblintools.circuit_breaker import CircuitBreaker, breaker_for


class _Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def _breaker(clock, failures=3, window_s=60.0, open_s=120.0):
    return CircuitBreaker(failures, window_s, open_s, clock=clock)


def test_breaker_stays_closed_below_the_failure_threshold():
    breaker = _breaker(_Clock())
    breaker.record_failure()
    breaker.record_failure()

    assert breaker.allow()
    assert breaker.state == "closed"


def test_breaker_opens_after_n_failures_in_the_window_and_blocks_calls():
    clock = _Clock()
    breaker = _breaker(clock)
    for _ in range(3):
        breaker.record_failure()

    assert breaker.state == "open"
    assert breaker.opens == 1
    clock.now = 119.0
    assert not breaker.allow()


def test_failures_outside_the_window_do_not_open_the_breaker():
    clock = _Clock()
    breaker = _breaker(clock)
    breaker.record_failure()
    breaker.record_failure()
    clock.now = 61.0
    breaker.record_failure()

    assert breaker.state == "closed"


def test_success_resets_the_failure_count():
    breaker = _breaker(_Clock())
    breaker.record_failure()
    breaker.record_failure()
    breaker.record_success()
    breaker.record_failure()
    breaker.record_failure()

    assert breaker.state == "closed"


def test_half_open_lets_a_single_probe_through_and_closes_on_success():
    clock = _Clock()
    breaker = _breaker(clock)
    for _ in range(3):
        breaker.record_failure()
    clock.now = 121.0

    assert breaker.allow()
    assert breaker.state == "half_open"
    assert not breaker.allow()
    breaker.record_success()
    assert breaker.state == "closed"
    assert breaker.allow()


def test_failed_probe_reopens_the_breaker_for_another_interval():
    clock = _Clock()
    breaker = _breaker(clock)
    for _ in range(3):
        breaker.record_failure()
    clock.now = 121.0
    assert breaker.allow()
    breaker.record_failure()

    assert breaker.state == "open"
    assert breaker.opens == 2
    clock.now = 200.0
    assert not breaker.allow()
    clock.now = 242.0
    assert breaker.allow()


def test_breaker_registry_shares_one_breaker_per_endpoint_and_settings():
    a = breaker_for("http://ocr-a.test", 5, 60.0, 120.0)
    b = breaker_for("http://ocr-a.test", 5, 60.0, 120.0)
    c = breaker_for("http://ocr-b.test", 5, 60.0, 120.0)

    assert a is b
    assert a is not c
