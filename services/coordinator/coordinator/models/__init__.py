# Re-export active WireGuard mesh models so Alembic's env.py can import a single
# symbol and have Base.metadata populated.
from coordinator.models.household import Household, HouseholdMember  # noqa: F401
from coordinator.models.mesh_node import MeshNode  # noqa: F401
from coordinator.models.pairing import PairingToken  # noqa: F401
