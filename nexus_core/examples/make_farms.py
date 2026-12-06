"""Write the two tables of the dairy region example, for any number of farms.

    python make_farms.py [N] [DIRECTORY]

farms.csv lists the farms (structure); farm_data_2020.csv holds their numbers.
The values are illustrative and repeatable (fixed seed).
"""
import sys
from pathlib import Path

import numpy as np


def write(n, directory):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(2020)
    names = np.char.add("F", np.char.zfill(np.arange(1, n + 1).astype(str), max(4, len(str(n)))))
    municipality = rng.integers(1, 21, n)
    herd = rng.integers(20, 400, n)
    land = np.round(herd * rng.uniform(0.3, 0.9, n), 1)
    milk = np.round(rng.normal(7000, 600, n), 0)
    with open(directory / "farms.csv", "w") as f:
        f.write("farm,municipality\n")
        f.writelines(f"{a},M{b:02d}\n" for a, b in zip(names, municipality))
    with open(directory / "farm_data_2020.csv", "w") as f:
        f.write("farm,herd,land_ha,milk_per_head\n")
        f.writelines(f"{a},{b},{c},{d:.0f}\n" for a, b, c, d in zip(names, herd, land, milk))


if __name__ == "__main__":
    write(int(sys.argv[1]) if len(sys.argv) > 1 else 200,
          sys.argv[2] if len(sys.argv) > 2 else Path(__file__).parent / "tables")
