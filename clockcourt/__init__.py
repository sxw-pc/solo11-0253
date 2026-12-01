from . import source,clock,lease
MODULES={'source':source,'clock':clock,'lease':lease}

from . import burnin, dispatch
MODULES.update(burnin=burnin, dispatch=dispatch)

from . import timeline, exposure, calibration
MODULES.update(timeline=timeline, exposure=exposure, calibration=calibration)

from . import window_budget, telemetry
MODULES.update(window_budget=window_budget, telemetry=telemetry)

from . import oscillator, energy
MODULES.update(oscillator=oscillator, energy=energy)

from . import phasectl
MODULES.update(phasectl=phasectl)
