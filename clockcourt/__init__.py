from . import source,clock,lease
MODULES={'source':source,'clock':clock,'lease':lease}

from . import burnin, dispatch
MODULES.update(burnin=burnin, dispatch=dispatch)

from . import timeline, exposure, calibration
MODULES.update(timeline=timeline, exposure=exposure, calibration=calibration)
