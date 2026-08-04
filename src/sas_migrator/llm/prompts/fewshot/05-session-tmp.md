# Ejemplo 5 — `temp_table_strategy: session_sql`: WORK nacido de la base como `#tmp` por `work_conn`

## Entrada (user)

```json
{"node_id": "check-analiticos", "node_label": "Check analíticos predefinidos", "strategy": "hybrid", "placement": "hybrid", "input_datasets": ["GOB.CLASIF", "GOB.EJECUCION", "WORK.EJEC_CGR"], "output_datasets": ["WORK.ANALIT_FALTANTE", "WORK.EJEC_CGR"], "output_tables": [], "macro_params": ["Year"], "db_aliases": ["GOB"], "temp_table_strategy": "session_sql"}
```

```sas
proc sql;
create table ejec_cgr as
select * from gob.ejecucion where año=&Year;

create table analit_faltante as
select t1.c_cuenta, t1.c_analitico, count(*) as n
from ejec_cgr t1
left join gob.clasif t2 on t1.c_cuenta = t2.c_cuenta
where t2.c_analitico is null
group by t1.c_cuenta, t1.c_analitico;

drop table ejec_cgr;
quit;
```

## Salida (NodeTranslation)

```json
{
  "node_id": "check-analiticos",
  "node_label": "Check analíticos predefinidos",
  "strategy": "hybrid",
  "imports": ["from sqlalchemy import text"],
  "cells": [
    "work_conn.execute(text(\"DROP TABLE IF EXISTS #ejec_cgr\"))\nsql_ejec_cgr = \"\"\"\nSELECT *\nINTO #ejec_cgr\nFROM GOB.dbo.EJECUCION\nWHERE AÑO = :year\n\"\"\"\nwork_conn.execute(text(sql_ejec_cgr), {\"year\": Year})\n",
    "sql_analit_faltante = \"\"\"\nSELECT t1.C_CUENTA, t1.C_ANALITICO, COUNT(*) AS n\nFROM #ejec_cgr t1\nLEFT JOIN GOB.dbo.CLASIF t2 ON t1.C_CUENTA = t2.C_CUENTA\nWHERE t2.C_ANALITICO IS NULL\nGROUP BY t1.C_CUENTA, t1.C_ANALITICO\n\"\"\"\nanalit_faltante = pd.read_sql(text(sql_analit_faltante), work_conn)\n_log(\"analit_faltante\", analit_faltante)\n"
  ],
  "traceability": {
    "sas_construct": "PROC SQL: WORK temporal desde tabla de BD + LEFT JOIN de control",
    "business_rule": "Analíticos del año sin clasificación asignada, contados por cuenta"
  },
  "confidence": "high",
  "warnings": [
    "EJEC_CGR se materializa como #ejec_cgr en la conexión de sesión (work_conn): los datos no pasan por pandas hasta el resultado final",
    "El SAS dropeaba EJEC_CGR al final; con la sesión el DROP TABLE IF EXISTS inicial cumple ese rol y hace la celda re-ejecutable"
  ]
}
```

Nota: con `temp_table_strategy: session_sql` el WORK que nace de la base se
crea SERVER-SIDE (`SELECT ... INTO #x`) por `work_conn` — nunca un
`pd.read_sql` para volver a subirlo. Todo SQL que nombra una tabla `#` usa
`work_conn` (la define la celda de configuración; no se crea ni se cierra);
`engine` queda para el SQL de tablas permanentes. El `DROP TABLE IF EXISTS #x`
previo al `SELECT INTO` es obligatorio y solo vale sobre nombres `#`.
