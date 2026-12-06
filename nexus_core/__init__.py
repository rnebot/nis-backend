"""nexus_core: the revised modelling language core of NIS, as a compiler.

Three stages, each usable alone:

    language   text  -> parsed model and issues          (front end)
    build      model -> columnar store on disk           (expansion kept lazy)
    solve      store -> result tables beside the store   (separate process)

The store is the contract: the builder writes it, every solver reads it
memory-mapped, and the service queries it for the user interface.
"""

__version__ = "0.17.0"
