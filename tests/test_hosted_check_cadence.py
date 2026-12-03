"""The hosted billing and dunning checks wake a hosted database, so they run on a cadence.

They run at most every six hours, and only if the app was used since the last run. Idle, they
still run once a day, so billing and dunning cannot fall more than a day behind.
"""

import meridian.server as server_module

HOUR = 3600


def test_hosted_checks_wait_six_hours_even_when_the_app_is_in_use():
    assert not server_module.hosted_checks_due(
        now=5 * HOUR, last_run=0, activity_seq=5, last_run_activity_seq=0
    )
    assert server_module.hosted_checks_due(
        now=6 * HOUR, last_run=0, activity_seq=5, last_run_activity_seq=0
    )


def test_idle_hosted_checks_run_once_a_day_not_every_six_hours():
    assert not server_module.hosted_checks_due(
        now=12 * HOUR, last_run=0, activity_seq=7, last_run_activity_seq=7
    )
    assert server_module.hosted_checks_due(
        now=24 * HOUR, last_run=0, activity_seq=7, last_run_activity_seq=7
    )


def test_defaults_are_six_hours_and_one_day():
    assert server_module.HOSTED_CHECK_INTERVAL_S == 6 * HOUR
    assert server_module.HOSTED_CHECK_IDLE_CATCHUP_S == 24 * HOUR
