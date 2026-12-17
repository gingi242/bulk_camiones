-- PostgreSQL 16. Aplicar una vez en la base de datos de capturas.
BEGIN;

CREATE SCHEMA esc_camiones;

CREATE TABLE esc_camiones.sesiones (
    id_sesion bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    codigo text NOT NULL UNIQUE CHECK (btrim(codigo) <> ''),
    archivo_origen text NOT NULL
        CHECK (archivo_origen IN ('escaneos.jsonl', 'escaneos.incompletos.jsonl')),
    estado text GENERATED ALWAYS AS (
        CASE archivo_origen WHEN 'escaneos.jsonl' THEN 'completa' ELSE 'incompleta' END
    ) STORED NOT NULL,
    simulada boolean NOT NULL,
    sha256_origen text NOT NULL CHECK (sha256_origen ~ '^[0-9a-f]{64}$'),
    importada_en timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE esc_camiones.escaneos (
    id_sesion bigint NOT NULL REFERENCES esc_camiones.sesiones (id_sesion) ON DELETE CASCADE,
    linea bigint NOT NULL CHECK (linea > 0),
    sensor text NOT NULL CHECK (sensor IN ('vertical', 'horizontal')),
    ip inet CHECK (family(ip) = 4 AND masklen(ip) = 32),
    serial_number bigint CHECK (serial_number >= 0),
    received_unix_ns bigint NOT NULL CHECK (received_unix_ns >= 0),
    elapsed_ns bigint NOT NULL CHECK (elapsed_ns >= 0),
    scan_counter bigint NOT NULL CHECK (scan_counter >= 0),
    telegram_counter bigint NOT NULL CHECK (telegram_counter >= 0),
    sensor_scan_start_us bigint NOT NULL CHECK (sensor_scan_start_us >= 0),
    sensor_transmission_us bigint NOT NULL CHECK (sensor_transmission_us >= 0),
    CHECK ((ip IS NULL) = (serial_number IS NULL)),
    PRIMARY KEY (id_sesion, linea)
);

CREATE TABLE esc_camiones.canales_distancia (
    id_sesion bigint NOT NULL,
    linea bigint NOT NULL,
    canal text NOT NULL CHECK (canal IN ('DIST1', 'DIST2', 'DIST3', 'DIST4', 'DIST5')),
    start_angle_deg double precision NOT NULL
        CHECK (start_angle_deg BETWEEN -214748.3648 AND 214748.3647),
    angle_step_deg double precision NOT NULL CHECK (angle_step_deg > 0 AND angle_step_deg <= 6.5535),
    distances_mm double precision[] NOT NULL,
    cantidad_muestras integer GENERATED ALWAYS AS (cardinality(distances_mm)) STORED NOT NULL
        CHECK (cantidad_muestras BETWEEN 1 AND 65535),
    CHECK (array_ndims(distances_mm) = 1 AND array_lower(distances_mm, 1) = 1),
    CHECK (NOT (distances_mm && '{NaN,Infinity,-Infinity}'::double precision[])),
    PRIMARY KEY (id_sesion, linea, canal),
    FOREIGN KEY (id_sesion, linea) REFERENCES esc_camiones.escaneos (id_sesion, linea) ON DELETE CASCADE
);

CREATE INDEX escaneos_por_sesion_sensor_tiempo
    ON esc_camiones.escaneos (id_sesion, sensor, elapsed_ns);

-- Cargar primero la tabla temporal lineas_captura (linea bigint, registro jsonb).
-- Ejecutar la carga y esta función en la misma conexión y transacción.
CREATE FUNCTION esc_camiones.importar_sesion(
    p_codigo text,
    p_archivo_origen text,
    p_sha256_origen text,
    p_simulada_vacia boolean DEFAULT false
)
RETURNS TABLE (id_sesion bigint, total_escaneos bigint, importada boolean)
LANGUAGE plpgsql
SET search_path = pg_catalog
AS $$
DECLARE
    sesion esc_camiones.sesiones%ROWTYPE;
    simulada_origen boolean;
    linea_invalida bigint;
    canal_invalido text;
    cantidad_escaneos bigint;
BEGIN
    SELECT coalesce(l.registro -> 'simulated' = 'true'::jsonb, false)
    INTO simulada_origen
    FROM pg_temp.lineas_captura AS l
    ORDER BY l.linea
    LIMIT 1;

    INSERT INTO esc_camiones.sesiones AS s (codigo, archivo_origen, simulada, sha256_origen)
    VALUES (p_codigo, p_archivo_origen, coalesce(simulada_origen, p_simulada_vacia), p_sha256_origen)
    ON CONFLICT (codigo) DO NOTHING
    RETURNING s.* INTO sesion;

    IF NOT FOUND THEN
        SELECT s.* INTO STRICT sesion
        FROM esc_camiones.sesiones AS s
        WHERE s.codigo = p_codigo
        FOR SHARE;

        IF sesion.archivo_origen IS DISTINCT FROM p_archivo_origen
            OR sesion.sha256_origen IS DISTINCT FROM p_sha256_origen
            OR sesion.simulada IS DISTINCT FROM coalesce(simulada_origen, p_simulada_vacia)
        THEN
            RAISE EXCEPTION 'La sesión % ya tiene otro archivo, contenido u origen', p_codigo;
        END IF;

        SELECT count(*) INTO cantidad_escaneos
        FROM esc_camiones.escaneos AS e
        WHERE e.id_sesion = sesion.id_sesion;

        RETURN QUERY SELECT sesion.id_sesion, cantidad_escaneos, false;
        RETURN;
    END IF;

    SELECT l.linea INTO linea_invalida
    FROM pg_temp.lineas_captura AS l
    WHERE jsonb_typeof(l.registro) IS DISTINCT FROM 'object'
       OR jsonb_typeof(l.registro -> 'distance_channels') IS DISTINCT FROM 'object'
       OR l.registro -> 'distance_channels' = '{}'::jsonb
       OR coalesce(l.registro -> 'simulated', 'false'::jsonb) IS DISTINCT FROM to_jsonb(sesion.simulada)
       OR CASE WHEN sesion.simulada THEN
              l.registro -> 'ip' IS DISTINCT FROM 'null'::jsonb
              OR l.registro -> 'serial_number' IS DISTINCT FROM 'null'::jsonb
          ELSE
              jsonb_typeof(l.registro -> 'ip') IS DISTINCT FROM 'string'
              OR jsonb_typeof(l.registro -> 'serial_number') IS DISTINCT FROM 'number'
          END
    ORDER BY l.linea
    LIMIT 1;

    IF FOUND THEN
        RAISE EXCEPTION 'Línea % con perfil, origen o canales inválidos', linea_invalida;
    END IF;

    SELECT l.linea, eco.nombre INTO linea_invalida, canal_invalido
    FROM pg_temp.lineas_captura AS l
    CROSS JOIN LATERAL jsonb_each(l.registro -> 'distance_channels') AS eco(nombre, datos)
    WHERE jsonb_typeof(eco.datos -> 'start_angle_deg') IS DISTINCT FROM 'number'
       OR jsonb_typeof(eco.datos -> 'angle_step_deg') IS DISTINCT FROM 'number'
       OR jsonb_typeof(eco.datos -> 'distances_mm') IS DISTINCT FROM 'array'
       OR jsonb_path_exists(
           eco.datos, '$.distances_mm[*] ? (@.type() != "number" && @.type() != "null")'
       )
    ORDER BY l.linea, eco.nombre
    LIMIT 1;

    IF FOUND THEN
        RAISE EXCEPTION 'Línea %, canal % con ángulos o distancias inválidos', linea_invalida, canal_invalido;
    END IF;

    INSERT INTO esc_camiones.escaneos (
        id_sesion, linea, sensor, ip, serial_number, received_unix_ns, elapsed_ns,
        scan_counter, telegram_counter, sensor_scan_start_us, sensor_transmission_us
    )
    SELECT sesion.id_sesion, l.linea, perfil.sensor, perfil.ip, perfil.serial_number,
           perfil.received_unix_ns, perfil.elapsed_ns, perfil.scan_counter,
           perfil.telegram_counter, perfil.sensor_scan_start_us, perfil.sensor_transmission_us
    FROM pg_temp.lineas_captura AS l
    CROSS JOIN LATERAL jsonb_to_record(l.registro) AS perfil(
        sensor text, ip inet, serial_number bigint, received_unix_ns bigint, elapsed_ns bigint,
        scan_counter bigint, telegram_counter bigint, sensor_scan_start_us bigint, sensor_transmission_us bigint
    );

    GET DIAGNOSTICS cantidad_escaneos = ROW_COUNT;

    IF p_archivo_origen = 'escaneos.jsonl' AND (
        SELECT count(DISTINCT e.sensor)
        FROM esc_camiones.escaneos AS e
        WHERE e.id_sesion = sesion.id_sesion
    ) <> 2 THEN
        RAISE EXCEPTION 'La sesión completa % requiere escaneos de ambos sensores', p_codigo;
    END IF;

    INSERT INTO esc_camiones.canales_distancia (id_sesion, linea, canal, start_angle_deg, angle_step_deg, distances_mm)
    SELECT sesion.id_sesion, l.linea, eco.nombre, canal.start_angle_deg, canal.angle_step_deg, canal.distances_mm
    FROM pg_temp.lineas_captura AS l
    CROSS JOIN LATERAL jsonb_each(l.registro -> 'distance_channels') AS eco(nombre, datos)
    CROSS JOIN LATERAL jsonb_to_record(eco.datos) AS canal(
        start_angle_deg double precision, angle_step_deg double precision, distances_mm double precision[]
    );

    RETURN QUERY SELECT sesion.id_sesion, cantidad_escaneos, true;
END;
$$;

CREATE VIEW esc_camiones.resumen_sesiones AS
SELECT s.id_sesion, s.codigo, s.estado, s.simulada, s.importada_en,
       count(e.linea) AS total_escaneos,
       count(e.linea) FILTER (WHERE e.sensor = 'vertical') AS escaneos_verticales,
       count(e.linea) FILTER (WHERE e.sensor = 'horizontal') AS escaneos_horizontales,
       min(e.received_unix_ns) AS primera_recepcion_ns,
       max(e.received_unix_ns) AS ultima_recepcion_ns,
       min(e.elapsed_ns) AS primer_elapsed_ns,
       max(e.elapsed_ns) AS ultimo_elapsed_ns
FROM esc_camiones.sesiones AS s
LEFT JOIN esc_camiones.escaneos AS e ON e.id_sesion = s.id_sesion
GROUP BY s.id_sesion;

-- La vista reproduce los índices desde cero que usa el lector de capturas.
CREATE VIEW esc_camiones.muestras_distancia AS
SELECT c.id_sesion, c.linea, c.canal,
       (muestra.posicion - 1)::integer AS indice_muestra,
       c.start_angle_deg + (muestra.posicion - 1) * c.angle_step_deg AS angulo_deg,
       muestra.distancia_mm
FROM esc_camiones.canales_distancia AS c
CROSS JOIN LATERAL unnest(c.distances_mm) WITH ORDINALITY AS muestra(distancia_mm, posicion);

COMMIT;
