# Extreme Rainfalls Increase Economic and Environmental Costs of Highway Freight

This repository accompanies the RTEE study of extreme rainfall and road freight
in China.


## Setup

Python 3.11 is recommended.

```bash
python -m pip install -r requirements.txt
```

## Run

```bash
# Manuscript-aligned economic equation chain, on synthetic inputs
python scripts/01_run_economic_loss_demo.py --config config/economic_loss_config.yaml
# Elasticity sensitivity checks (theta = 3, 4.5, 6)
python scripts/01_run_economic_loss_demo.py --theta 3.0
python scripts/01_run_economic_loss_demo.py --theta 6.0
# Run automated economic-module tests
python -m unittest discover -s tests -v
# Separate GPS/grid/emissions demonstration
python scripts/00_run_demo.py --config config/demo_config.yaml
```

## Citation and license

Please cite the associated article when using or adapting these workflows.
Repository citation metadata are provided in `CITATION.cff`. The repository
uses the MIT license.
