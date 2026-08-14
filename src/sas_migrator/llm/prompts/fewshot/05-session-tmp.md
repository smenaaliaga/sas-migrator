# Ejemplo 5 — `temp_table_strategy: session_sql`: WORK nacido de la base como `#tmp` por `work_conn`, APPEND server-side

## Entrada (user)

```json
{"node_id": "check-analiticos", "node_label": "Check analíticos predefinidos", "strategy": "hybrid", "placement": "hybrid", "input_datasets": ["GOB.CLASIF", "GOB.EJECUCION", "WORK.EJEC_CGR"], "output_datasets": ["WORK.ANALIT_FALTANTE", "WORK.EJEC_CGR"], "output_tables": ["GOB.CLASIF_PROP"], "macro_params": ["Year"], "db_aliases": ["GOB"], "temp_table_strategy": "session_sql"}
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

insert into gob.clasif_prop
select c_cuenta, c_analitico, n from analit_faltante;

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
    "work_conn.execute(text(\"DROP TABLE IF EXISTS #ejec_cgr\"))\n# año interpolado como entero: un bind mataría la #tmp (sp_prepexec)\nsql_ejec_cgr = f\"\"\"\nSELECT *\nINTO #ejec_cgr\nFROM GOB.dbo.EJECUCION\nWHERE AÑO = {int(Year)}\n\"\"\"\nwork_conn.execute(text(sql_ejec_cgr))\n",
    "work_conn.execute(text(\"DROP TABLE IF EXISTS #analit_faltante\"))\nsql_analit_faltante = \"\"\"\nSELECT t1.C_CUENTA, t1.C_ANALITICO, COUNT(*) AS N\nINTO #analit_faltante\nFROM #ejec_cgr t1\nLEFT JOIN GOB.dbo.CLASIF t2 ON t1.C_CUENTA = t2.C_CUENTA\nWHERE t2.C_ANALITICO IS NULL\nGROUP BY t1.C_CUENTA, t1.C_ANALITICO\n\"\"\"\nwork_conn.execute(text(sql_analit_faltante))\nanalit_faltante = pd.read_sql(text(\"SELECT * FROM #analit_faltante\"), work_conn)\n_log(\"analit_faltante\", analit_faltante)\n",
    "# INSERT server-side: el append no baja los datos a pandas\ncols_clasif_prop = \"C_CUENTA, C_ANALITICO, N\"\nsql_append_clasif_prop = f\"\"\"\nINSERT INTO GOB.dbo.CLASIF_PROP ({cols_clasif_prop})\nSELECT {cols_clasif_prop}\nFROM #analit_faltante\n\"\"\"\nres = work_conn.execute(text(sql_append_clasif_prop))\n_log(\"APPEND GOB.dbo.CLASIF_PROP\", res.rowcount)\n"
  ],
  "traceability": {
    "sas_construct": "PROC SQL: WORK temporal desde tabla de BD + LEFT JOIN de control + INSERT acumulativo",
    "business_rule": "Analíticos del año sin clasificación asignada, contados por cuenta y acumulados en la tabla de propuestas"
  },
  "confidence": "high",
  "warnings": [
    "EJEC_CGR y ANALIT_FALTANTE se materializan como #tmp en la conexión de sesión (work_conn): los datos no pasan por pandas salvo la lectura final de control",
    "Year va interpolado como entero, igual que en todo el SQL del proyecto — y en el SELECT INTO además es obligatorio: un bind pasa por sp_prepexec y la #tmp no sobrevive al statement",
    "El INSERT a GOB.CLASIF_PROP acumula: re-ejecutar duplica, igual que el SAS original",
    "El SAS dropeaba EJEC_CGR al final; con la sesión el DROP TABLE IF EXISTS inicial cumple ese rol y hace la celda re-ejecutable"
  ]
}
```

Nota: con `temp_table_strategy: session_sql` el WORK que nace de la base se
crea SERVER-SIDE (`SELECT ... INTO #x`) por `work_conn` — nunca un
`pd.read_sql` para volver a subirlo. Los macro params van interpolados como
literal controlado (`{int(Year)}`, `'{Analista}'`) en todo el SQL, y en ESE
statement el comentario lo justifica: con un bind pyodbc pasa por sp_prepexec
y la `#tmp` muere con el scope. Todo SQL que nombra una tabla `#` usa `work_conn` (la define la celda
de configuración; no se crea ni se cierra); `engine` queda para el SQL de
tablas permanentes. El `DROP TABLE IF EXISTS #x` previo al `SELECT INTO` es
obligatorio y solo vale sobre nombres `#`. El APPEND a una tabla permanente
con la fuente en una `#tmp` es `INSERT INTO ... SELECT` por `work_conn`, con
columnas explícitas (el FORCE de PROC APPEND alinea por nombre) y el
`res.rowcount` logueado — bajar la `#tmp` a pandas para un `to_sql(append)`
es un round-trip inútil.
