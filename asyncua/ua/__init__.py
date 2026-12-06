# the order is important, some classes are overriden; a type checker keeps the first definition it sees
from typing import TYPE_CHECKING

from .attribute_ids import AttributeIds
from .object_ids import ObjectIds
from .object_ids import ObjectIdNames
from .status_codes import StatusCodes
if TYPE_CHECKING:
    from .uaprotocol_hand import *
    from .uaprotocol_auto import *
else:
    from .uaprotocol_auto import *
    from .uaprotocol_hand import *
from .uatypes import *  # TODO: This should be renamed to uatypes_hand
from .node_ids import NodeIds
from .uaerrors import UaStatusCodeErrors
