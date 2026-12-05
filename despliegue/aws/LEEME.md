# Demostración en AWS

El sistema completo en una máquina de AWS que se enciende solo para la demostración, en
**https://alertas-lalucha.duckdns.org**. Nada se sube a mano: GitHub construye las imágenes, la
máquina las baja al encender y se apaga sola.

```
push a diez-sensores ──> GitHub Actions ("Imágenes para AWS") ──> imágenes en ghcr.io
                                                     │                    │
"Demo en AWS" (encender/apagar) ──> máquina EC2 ─────┴── al encender: arrancar.sh
                                     ├─ Caddy (HTTPS, Let's Encrypt)   ├─ secretos de Parameter Store
                                     ├─ servicio de monitoreo          ├─ modelos y datos de S3
                                     ├─ PostgreSQL, MLflow             ├─ IP nueva -> DuckDNS
                                     └─ simulador (API y emisor)       └─ apagado automático (4 h)
```

| Archivo | Para qué |
|---|---|
| `plantilla.yml` | CloudFormation: crea la máquina, su cortafuegos, el bucket y los permisos (también el rol que usa GitHub, sin claves guardadas) |
| `compose.yml` | Los servicios en la máquina, con las imágenes de ghcr.io y Caddy delante |
| `Caddyfile` | HTTPS para el dominio, con certificado que Caddy saca y renueva solo |
| `arrancar.sh` | Corre en cada encendido y en cada despliegue (ver el encabezado) |

**Costo:** una t3.xlarge cuesta unos 0,17 USD por hora mientras está encendida; apagada solo se paga
el disco (40 GB). Con unas 40 horas al mes son menos de 10 USD.

## Preparación (una sola vez)

### 1. DuckDNS
1. Entra a https://www.duckdns.org con tu cuenta de GitHub o Google.
2. Crea el subdominio `alertas-lalucha` (la IP no importa: la pone la máquina al encender).
3. Copia el **token** que aparece arriba. No lo pegues en ningún archivo; va en el paso 5.

### 2. El simulador en GitHub (privado)
1. En GitHub crea el repositorio **privado** `evproyectos/simulador_sensores`, vacío (si ya existe,
   sigue con el punto 2).
2. En `D:\Practica_Profesional\Simulador_sensor` (el remoto `origin` ya apunta ahí):
   ```
   git push -u origin main
   ```
3. Crea un token para que GitHub Actions lo lea: *Settings → Developer settings → Fine-grained
   tokens → Generate new token*, con acceso solo a `simulador_sensores` y permiso **Contents: Read**.

### 3. La infraestructura en AWS
1. En la consola de AWS, elige la región **us-east-1 (N. Virginia)** arriba a la derecha.
2. **CloudFormation → Create stack → With new resources**, sube `plantilla.yml`.
3. Nombre de la pila: `alertas-lalucha`. Deja los parámetros como vienen (si la cuenta ya tenía el
   proveedor OIDC de GitHub, pon `CrearProveedorOIDC = no`).
4. Marca *I acknowledge that AWS CloudFormation might create IAM resources* y crea la pila.
5. Cuando termine, en **Outputs** quedan `Maquina`, `RolGitHub`, `Bucket` y `Tablero`.

La máquina enciende una vez al crearse; todavía no tiene imágenes ni datos, así que no levanta el
sistema y se apaga sola en 4 horas (o apágala con el paso 8).

### 4. Modelos y datos del simulador (S3)
En **S3 → el bucket de Outputs → Upload**, arrastra las carpetas de modo que quede así:
```
modelos/                     <- el contenido de D:\Practica_Profesional\Modelo_calidad_agua\modelos
datos/dtown/final/           <- el contenido de D:\Practica_Profesional\Simulador_sensor\datos\dtown\final
```
Cuando reentrenes, sube de nuevo `modelos/`: la máquina la sincroniza en cada encendido.

### 5. Secretos (Parameter Store)
En **Systems Manager → Parameter Store → Create parameter**, tipo **SecureString**:

| Nombre | Valor |
|---|---|
| `/alertas-lalucha/duckdns_token` | el token de DuckDNS |
| `/alertas-lalucha/ghcr_token` | un token clásico de GitHub con permiso `read:packages` (para bajar las imágenes) |
| `/alertas-lalucha/env/POSTGRES_PASSWORD` | una contraseña larga para la base de datos |
| `/alertas-lalucha/env/GOOGLE_MAPS_CLAVE` | la clave del mapa |

Todo lo que pongas bajo `/alertas-lalucha/env/` termina en el `.env` del servicio con ese nombre:
por ejemplo `SMTP_SERVIDOR`, `SMTP_PUERTO`, `SMTP_USUARIO`, `SMTP_CONTRASENA`, `SMTP_REMITENTE`,
`CLAVES_API` o `TELEGRAM_TOKEN` (ver `.env.ejemplo`). `URL_DASHBOARD` lo pone la máquina sola.

En la clave de Google Maps agrega el sitio `https://alertas-lalucha.duckdns.org/*` a las
restricciones, o el mapa no carga.

### 6. GitHub
En `evproyectos/Monitoreo_calidad_agua` → *Settings → Secrets and variables → Actions*:

| Tipo | Nombre | Valor |
|---|---|---|
| Secret | `AWS_ROL` | `RolGitHub` de los Outputs |
| Secret | `SIMULADOR_TOKEN` | el token del paso 2 |
| Variable | `AWS_REGION` | `us-east-1` |
| Variable | `AWS_MAQUINA` | `Maquina` de los Outputs |

Copia los workflows `imagenes-aws.yml` y `demo-aws.yml` a `.github/workflows/`.

### 7. Primeras imágenes
Haz push a `diez-sensores` (o *Actions → Imágenes para AWS → Run workflow*). Tarda unos 10 minutos
la primera vez; después, lo que cambie.

## Uso

### 8. Encender y apagar
*Actions → Demo en AWS → Run workflow* → `encender` o `apagar`. Al encender, el workflow espera a
que el tablero responda y deja la dirección en el resumen. La primera vez tarda más (baja las
imágenes y saca el certificado). Se apaga sola 4 horas después de encender o de cada despliegue
(parámetro `HorasEncendida` de la pila).

Un push a `diez-sensores` con la máquina encendida la actualiza sola al terminar las imágenes.

### 9. Primer administrador
Con la máquina encendida: **EC2 → la máquina → Connect → Session Manager → Connect**, y en la
terminal que se abre en el navegador:
```
cd /opt/alertas/Monitoreo_calidad_agua/despliegue/aws
sudo docker compose --env-file ../../.env -f compose.yml exec monitoreo \
     python -m monitoreo.usuarios --crear-admin tu-correo@ejemplo.com "Tu nombre"
```
Pide la contraseña dos veces. Los demás usuarios se crean desde el tablero (página Usuarios).

### Si algo falla
En la misma terminal de Session Manager:
```
sudo journalctl -u alertas-demo -n 100            # lo que hizo arrancar.sh al encender
cd /opt/alertas/Monitoreo_calidad_agua/despliegue/aws
sudo docker compose --env-file ../../.env -f compose.yml ps
sudo docker compose --env-file ../../.env -f compose.yml logs --tail 80 monitoreo
```

### Antes de mostrarlo en público
- El tablero queda en internet: vuelve a poner el crédito de Open-Meteo en el pie de página
  (`frontend/src/App.jsx`, está en un comentario), que pide su licencia CC BY 4.0.
- Los datos son los del simulador (la prueba de may–ago 2026 enviada como si llegara ahora).

### Borrar todo
**CloudFormation → la pila → Delete** borra la máquina, su disco y los permisos. El bucket hay que
vaciarlo antes (S3 → el bucket → Empty).
