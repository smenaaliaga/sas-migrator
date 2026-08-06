# Tabla de patrones: SAS SQL → T-SQL (ejecuta en la BD)

El SQL corre donde viven los datos, vía `pd.read_sql(text(sql), engine,
params=...)` para lecturas y `engine.begin()` + `conn.execute(text(sql))`
para escrituras. El SQL es un string LITERAL con parámetros `:nombre` —
jamás f-strings.

| SAS | T-SQL |
|---|---|
| `CREATE TABLE lib.t AS SELECT ...` | `SELECT ... INTO base.dbo.t` (tabla nueva) o DELETE+INSERT (tabla existente) |
| `CREATE TABLE work.t AS SELECT ... FROM lib.x` (session_sql) | `DROP TABLE IF EXISTS #t; SELECT ... INTO #t FROM BASE.dbo.X ...` por `work_conn` — server-side, sin pasar por pandas; los macro params van interpolados como literal (`{int(Year)}`), no `:param` — un bind pasa por sp_prepexec y la `#t` no sobrevive |
| `CREATE TABLE work.t AS SELECT ... FROM lib.x` (dataframe) | `t = pd.read_sql(text("SELECT ... FROM BASE.dbo.X ..."), engine, params=...)` y pandas de ahí en adelante |
| SQL posterior que consume `work.t` | (session_sql) el mismo SQL contra `#t`, por `work_conn` · (dataframe) inline de la consulta fuente o merge en pandas |
| `LIBREF.TABLA` | `BASE.dbo.TABLA` según el mapeo de db_connections.yaml (alias = libref) |
| `&periodo` en WHERE | parámetro `:periodo` (sqlalchemy `text()` + params) — salvo dentro de un `SELECT ... INTO #x`, donde va interpolado como literal controlado (`{int(periodo)}`) |
| `PROC APPEND BASE=lib.t DATA=work.x` (session_sql) | `INSERT INTO BASE.dbo.T (<cols>) SELECT <cols> FROM #x` por `work_conn`, columnas explícitas (el FORCE alinea por nombre) + `res = ...execute(...)` para el rowcount — nunca bajar la `#x` a pandas para un `to_sql(append)` |
| `CONNECT TO x; EXECUTE (...) BY x;` (passthrough) | el SQL interno se conserva casi literal — ya era SQL nativo |
| `SELECT ... FROM connection to x (...)` | `pd.read_sql(text(sql_interno), engine)` |
| `%SYSFUNC(TODAY())` / `DATE()` | `CAST(GETDATE() AS date)` |
| `PUT(x, yymmn6.)` | `FORMAT(fecha, 'yyyyMM')` / `CONVERT(varchar(6), fecha, 112)` |
| `INTNX('month', hoy, -1)` | `DATEADD(month, -1, fecha)` |
| `DATEPART(dt)` | `CAST(dt AS date)` |
| `COALESCE` / `CASE WHEN` | idénticos en T-SQL |
| `UPCASE/LOWCASE` | `UPPER/LOWER` |
| `SUBSTR(s,i,n)` | `SUBSTRING(s, i, n)` |
| `CATX(sep, a, b)` | `CONCAT_WS(sep, a, b)` |
| `INPUT(s, best.)` | `TRY_CAST(s AS float)` |
| outer union corr | `UNION ALL` con columnas alineadas explícitas |
| `CALCULATED alias` | repetir la expresión o usar CTE/subquery (T-SQL no permite alias en WHERE) |

## Semántica de escritura (espejo del SAS, no invención)

```
-- SAS reemplazaba (CREATE TABLE sobre tabla existente):
DELETE FROM BASE.dbo.T;
INSERT INTO BASE.dbo.T (...) SELECT ...;

-- SAS acumulaba (PROC APPEND / INSERT INTO): append tal cual + warning.
-- Fuente en la sesión (una #tmp): el append es server-side, por work_conn:
--   res = work_conn.execute(text("INSERT INTO BASE.dbo.T (<cols>) SELECT <cols> FROM #tmp"))
-- Fuente solo en pandas: to_sql(..., if_exists="append").
```

- `sql_pushdown`: TODO el cómputo va en el SQL (joins, agregaciones, CASE) —
  pandas solo dispara la ejecución y verifica conteos. Nada de leer la tabla
  completa para procesarla en pandas.
- `hybrid`: el `WHERE` del extract filtra al mínimo necesario; el resto del
  cómputo en pandas; la escritura replica la semántica SAS del nodo.
- `DELETE`/`JOIN` correlacionado contra un dataset WORK (session_sql): el
  WORK se materializa como `#tmp` por `work_conn` (server-side si nace de la
  base; `to_sql("#tmp_x", work_conn, if_exists="replace")` si ya estaba en
  pandas) y el statement corre por la MISMA `work_conn`:
  `work_conn.execute(text("DELETE t FROM BASE.dbo.T t WHERE EXISTS (SELECT 1 FROM #tmp_x x WHERE x.k = t.k)"))`.
