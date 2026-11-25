import asyncio

import pytest


@pytest.fixture(scope="session", autouse=True)
def selector_event_loop_policy():
    previous = asyncio.get_event_loop_policy()
    policy_class = getattr(
        asyncio, "WindowsSelectorEventLoopPolicy", asyncio.DefaultEventLoopPolicy
    )
    asyncio.set_event_loop_policy(policy_class())
    yield
    asyncio.set_event_loop_policy(previous)
