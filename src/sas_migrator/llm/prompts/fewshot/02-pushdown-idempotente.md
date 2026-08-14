# Ejemplo 2 — strategy `sql_pushdown`: JOIN + escritura idempotente

## Entrada (user)

```json
{"node_id": "proc-sql-join", "node_label": "Resumen por región", "strategy": "sql_pushdown", "placement": "sql_pushdown", "input_datasets": ["GOB.VENTAS", "GOB.SUCURSALES"], "output_tables": ["GOB.RESUMEN"], "macro_params": ["periodo"], "db_aliases": ["GOB"]}
```

```sas
proc sql;
  create table gob.resumen as
  select a.id, b.region, sum(a.monto) as total
  from gob.ventas a
  inner join gob.sucursales b on a.suc = b.suc
  where a.periodo = &periodo
  group by a.id, b.region;
quit;
```

## Salida (NodeTranslation)

```json
{
  "node_id": "proc-sql-join",
  "node_label": "Resumen por región",
  "strategy": "sql_pushdown",
  "imports": ["from sqlalchemy import text"],
  "cells": [
    "sql_resumen = f\"\"\"\nSELECT a.id, b.region, SUM(a.monto) AS total\nFROM GOB.dbo.VENTAS a\nINNER JOIN GOB.dbo.SUCURSALES b ON a.suc = b.suc\nWHERE a.periodo = {int(periodo)}\nGROUP BY a.id, b.region\n\"\"\"\nwith engine.connect() as conn:\n    res = conn.execute(text(sql_resumen))\n    resumen = pd.DataFrame(res.fetchall(), columns=list(res.keys()))\n_log(\"resumen\", resumen)\n",
    "with engine.begin() as conn:\n    res = conn.execute(text(f\"DELETE FROM GOB.dbo.RESUMEN WHERE periodo = {int(periodo)}\"))\n    _log(\"DELETE GOB.dbo.RESUMEN\", res.rowcount)\nresumen.to_sql(\"RESUMEN\", engine, schema=\"dbo\", if_exists=\"append\", index=False)\n"
  ],
  "traceability": {
    "sas_construct": "PROC SQL CREATE TABLE con INNER JOIN y agregación",
    "business_rule": "Resumen de montos por cliente y región del periodo, escrito idempotente"
  },
  "confidence": "medium",
  "warnings": [
    "El nombre de base GOB asume el mapeo por defecto libref→base (db_connections.yaml)"
  ]
}
```

Nota: `GOB.RESUMEN` no viene en `created_tables` —ya existe en la base—, así
que el reemplazo estilo SAS es `DELETE FROM` + append: nunca `DROP TABLE` ni
`if_exists="replace"` sobre una tabla con DDL que preservar. `&periodo` es
`macro_params`: se usa el NOMBRE (`periodo`, definido en la celda de
parámetros), jamás el literal, y va INTERPOLADO en el SQL como literal
controlado (`{int(periodo)}`) — nunca como bind `:periodo` ni como `?`
posicional. Fijate CÓMO corre la lectura parametrizada: por el `execute` de
una conexión que la celda abre, no con `params=` de `pd.read_sql` — así
comparte conexión con el SQL de alrededor en vez de tomar otra del pool.
