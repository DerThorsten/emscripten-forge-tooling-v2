# Python API

Every command is also a function. The `emforge` command only parses its
arguments, calls the function and prints what it returns.

```python
import emforge

emforge.order("numpy", config="path/to/recipes-repo/emforge.toml")
result = emforge.build("numpy", platform="emscripten-wasm32", dry_run=True)
result["commands"]  # what would have run
```

A function that cannot do its job raises `emforge.Error`.

```{eval-rst}
.. automodule:: emforge.api
   :members:
```
