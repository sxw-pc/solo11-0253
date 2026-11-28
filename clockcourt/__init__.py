from . import source,clock,lease
MODULES={'source':source,'clock':clock,'lease':lease}

from . import divider, probe
MODULES.update(divider=divider, probe=probe)

from . import cadence_order
MODULES.update(cadence_order=cadence_order)
