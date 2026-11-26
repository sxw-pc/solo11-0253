from . import source,clock,lease
MODULES={'source':source,'clock':clock,'lease':lease}

from . import burnin, dispatch
MODULES.update(burnin=burnin, dispatch=dispatch)
