"""Live product services: the business logic behind the Live operations.

Run inside the Host process, many requests at once on the Host's request threads.
Rules (docs/architecture/design/02-product-services.md s4-s5, checked by
``scripts/dev/check_product_boundaries.py``):

* no NautilusTrader and no installed strategy code -- anything that needs them runs in
  the strategy inspection subprocess (``algorover.inspection``) or a task subprocess;
* no process-global writes (``os.environ``, working directory, ``sys.path``);
* the signed-in account comes from the request context (``platform.paths``), never
  from the environment.
"""
