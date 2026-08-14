# Ejemplo 6 — `created_tables`: la tabla la CREA el flujo, no es un insumo

## Entrada (user)

```json
{"node_id": "crea-sifmi", "node_label": "SIFMI trimestral", "strategy": "hybrid", "placement": "hybrid", "input_datasets": ["WORK.SIFMI"], "output_datasets": ["TABLAS.SIFMI"], "output_tables": ["TABLAS.SIFMI"], "created_tables": ["TABLAS.SIFMI"], "macro_params": [], "db_aliases": ["TABLAS"], "file_imports": [{"path": "/samba/BCCH/CONTROLES/SIFMI.xlsx", "dbms": "XLSX", "out": "SIFMI", "sheet": "SIFMI_SAS", "getnames": "YES"}]}
```

```sas
proc import datafile="/samba/BCCH/CONTROLES/SIFMI.xlsx"
dbms=XLSX out=SIFMI replace;
      sheet="SIFMI_SAS";
      getnames=YES;
run;
/*CREA BASE DE DATOS SIFMI*/
PROC SQL;
CREATE TABLE TABLAS.SIFMI AS
SELECT 'P' AS MONEDA, Año as AÑO, 51 AS SECTOR, Empresas_pagados*-1 AS DATO FROM WORK.SIFMI
UNION ALL
SELECT 'P' AS MONEDA, Año as AÑO, 511 AS SECTOR, Hogares_pagados*-1 AS DATO FROM WORK.SIFMI;
QUIT;
PROC SQL; DELETE FROM TABLAS.SIFMI WHERE AÑO=.; QUIT;
```

## Salida (NodeTranslation)

```json
{
  "node_id": "crea-sifmi",
  "node_label": "SIFMI trimestral",
  "strategy": "hybrid",
  "imports": ["from pathlib import Path", "from sqlalchemy import text"],
  "cells": [
    "# /*IMPORTA DATA*/\nruta_sifmi = Path(\"data\") / \"CONTROLES\" / \"SIFMI.xlsx\"\nsifmi = pd.read_excel(ruta_sifmi, sheet_name=\"SIFMI_SAS\")\n_log(\"sifmi\", sifmi)\n",
    "# /*CREA BASE DE DATOS SIFMI*/\n# Las 2 ramas del UNION ALL: (sector, columna origen, signo)\n_ramas_sifmi = [(51, \"Empresas_pagados\", -1), (511, \"Hogares_pagados\", -1)]\ntablas_sifmi = pd.concat(\n    [\n        pd.DataFrame({\n            \"MONEDA\": \"P\",\n            \"AÑO\": sifmi[\"Año\"],\n            \"SECTOR\": _sector,\n            \"DATO\": sifmi[_col] * _signo,\n        })\n        for _sector, _col, _signo in _ramas_sifmi\n    ],\n    ignore_index=True,\n)\n_log(\"tablas_sifmi\", tablas_sifmi)\n",
    "# CREATE TABLE TABLAS.SIFMI AS ... -> la tabla la crea este flujo desde el\n# Excel en cada corrida: se reemplaza entera, no se le anexa\n_cols_sifmi = [\"MONEDA\", \"AÑO\", \"SECTOR\", \"DATO\"]\ntablas_sifmi[_cols_sifmi].to_sql(\n    \"SIFMI\", engine, schema=\"dbo\", if_exists=\"replace\", index=False\n)\n_log(\"CREATE TABLAS.dbo.SIFMI\", tablas_sifmi)\n",
    "# DELETE FROM TABLAS.SIFMI WHERE AÑO=. -> corre contra la tabla ya creada,\n# en el mismo orden que el SAS (el faltante de SAS es NULL en SQL Server)\nwith engine.begin() as conn:\n    res = conn.execute(text(\"DELETE FROM TABLAS.dbo.SIFMI WHERE AÑO IS NULL\"))\n    _log(\"DELETE TABLAS.dbo.SIFMI\", res.rowcount)\n"
  ],
  "traceability": {
    "sas_construct": "PROC IMPORT XLSX + PROC SQL CREATE TABLE con UNION ALL + DELETE",
    "business_rule": "Base trimestral de intereses SIFMI por sector, rehecha desde la planilla de controles y sin los periodos sin año"
  },
  "confidence": "high",
  "warnings": [
    "TABLAS.SIFMI está en created_tables: el flujo la arma en cada corrida desde SIFMI.xlsx, así que se escribe con if_exists='replace' — los tipos los infiere pandas",
    "Ruta del SAS /samba/BCCH/CONTROLES/SIFMI.xlsx traducida a data/CONTROLES/SIFMI.xlsx"
  ]
}
```

Nota: `TABLAS.SIFMI` viene en `created_tables`, así que NO es una base que
exista: la arma este mismo nodo desde el Excel. Por eso se CREA
(`if_exists="replace"`) en vez de `DELETE FROM` sin WHERE + append — que es lo
correcto para una tabla existente y acá revienta la primera corrida, porque no
hay tabla que vaciar. Si el dato viniera de la base en vez de pandas, la forma
es `DROP TABLE IF EXISTS TABLAS.dbo.SIFMI` + `SELECT ... INTO TABLAS.dbo.SIFMI`.
Y fijate el ORDEN: el `DELETE FROM TABLAS.SIFMI WHERE AÑO=.` del SAS se
traduce como un DELETE contra la tabla ya escrita — no como un `dropna` en
pandas antes de subirla. Adelantarlo a pandas da el mismo número hoy y esconde
que el statement era de la base.
