- Loading a workflow no longer reports a `graph-access-while-loading` strict-mode warning for nodes with a
  list parameter that has `max_items`, such as `Nano Banana`'s image inputs. The engine's own item-limit
  check asked whether the list was connected before the load had made its connections.
