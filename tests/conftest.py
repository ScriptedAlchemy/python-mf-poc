import pytest

import module_federation
from module_federation.runtime.global_state import reset_federation_global_info


@pytest.fixture(autouse=True)
def fresh_federation_globals():
    reset_federation_global_info()
    module_federation._instance = None
    yield
    reset_federation_global_info()
    module_federation._instance = None
