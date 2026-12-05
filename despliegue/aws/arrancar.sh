#!/usr/bin/env bash
# Arranca (o actualiza) el sistema en la máquina EC2 de la demostración (despliegue/aws/LEEME.md).
#
# Corre solo cada vez que la máquina enciende (servicio alertas-demo de systemd, lo instala la
# plantilla de CloudFormation) y cada vez que el workflow "Imágenes para AWS" publica imágenes
# nuevas. Correrlo dos veces da lo mismo que una.
#
#   0. programa el apagado automático (HORAS_ENCENDIDA), por si se olvida apagar la máquina; va
#      primero para que valga aunque algo de lo que sigue falle;
#   1. trae la última versión de este repositorio (compose.yml, Caddyfile y este script);
#   2. arma el .env con los parámetros de AWS (Parameter Store, /<prefijo>/env/*): las claves no
#      quedan en el repositorio ni en la plantilla;
#   3. le avisa a DuckDNS la IP de esta máquina (cambia cada vez que enciende);
#   4. baja del bucket S3 los modelos y los datos del simulador;
#   5. baja las imágenes nuevas y levanta todo con docker compose.
set -euo pipefail
export PATH="/snap/bin:$PATH"          # aws (snap), también cuando lo corre Run Command

set -a                            # BUCKET, PREFIJO, SUBDOMINIO, HORAS_ENCENDIDA, RAMA y la región de AWS
source /etc/alertas.conf          # (los escribe la plantilla al crear la máquina)
set +a
BASE=/opt/alertas
REPO=$BASE/Monitoreo_calidad_agua
AQUI=$REPO/despliegue/aws
ENV=$REPO/.env
DOMINIO="$SUBDOMINIO.duckdns.org"
log() { echo "[alertas] $*"; }

parametro() {                     # valor de un parámetro de Parameter Store (vacío si no existe)
  aws ssm get-parameter --name "/$PREFIJO/$1" --with-decryption --query Parameter.Value --output text 2>/dev/null || true
}

if [ -z "${ALERTAS_ACTUALIZADO:-}" ]; then
  log "0. apagado automático en $HORAS_ENCENDIDA h"
  shutdown -c 2>/dev/null || true
  shutdown -h "+$((HORAS_ENCENDIDA * 60))" "Apagado automático de la demostración" 2>/dev/null || true

  log "1. código"
  git -C "$REPO" fetch --quiet origin "$RAMA"
  git -C "$REPO" checkout --quiet -B "$RAMA" "origin/$RAMA"
  # este mismo archivo puede haber cambiado: se sigue con la versión nueva desde el principio
  ALERTAS_ACTUALIZADO=1 exec bash "$AQUI/arrancar.sh"
fi

log "2. secretos -> .env"
(
umask 077                         # solo el .env queda privado; lo demás, con permisos normales
{
  echo "# lo escribe arrancar.sh con los parámetros /$PREFIJO/env/* de AWS: no editar aquí"
  aws ssm get-parameters-by-path --path "/$PREFIJO/env/" --with-decryption --recursive \
      --query 'Parameters[].[Name,Value]' --output text |
    while IFS=$'\t' read -r nombre valor; do echo "${nombre##*/}=$valor"; done
  echo "DOMINIO=$DOMINIO"
  echo "URL_DASHBOARD=https://$DOMINIO"
} > "$ENV.nuevo"
mv "$ENV.nuevo" "$ENV"
)

log "3. DuckDNS -> IP de esta máquina"
TOKEN_DUCKDNS=$(parametro duckdns_token)
if [ -n "$TOKEN_DUCKDNS" ]; then
  # sin ip=, DuckDNS toma la IP pública desde la que llega la solicitud: la de esta máquina
  respuesta=$(curl -fsS --retry 5 "https://www.duckdns.org/update?domains=$SUBDOMINIO&token=$TOKEN_DUCKDNS&ip=" || true)
  [ "$respuesta" = "OK" ] && log "   $DOMINIO actualizado" || log "   DuckDNS no aceptó la actualización ($respuesta)"
else
  log "   falta el parámetro /$PREFIJO/duckdns_token: el dominio no apunta a esta máquina"
fi

log "4. modelos y datos del simulador (s3://$BUCKET)"
mkdir -p "$BASE/Modelo_calidad_agua/modelos" "$BASE/Simulador_sensor/datos"
aws s3 sync --only-show-errors --delete "s3://$BUCKET/modelos/" "$BASE/Modelo_calidad_agua/modelos/"
aws s3 sync --only-show-errors --delete "s3://$BUCKET/datos/" "$BASE/Simulador_sensor/datos/"
# el simulador crea estas carpetas al importar sus rutas, pero aquí las ve de solo lectura: S3 no
# guarda carpetas vacías, así que se crean antes (las demás vienen con los archivos)
mkdir -p "$BASE/Simulador_sensor/datos/redes" "$BASE/Simulador_sensor/datos/dtown/escenario"

log "5. imágenes y servicios"
TOKEN_GHCR=$(parametro ghcr_token)
USUARIO_GHCR=$(parametro ghcr_usuario)
if [ -n "$TOKEN_GHCR" ]; then
  echo "$TOKEN_GHCR" | docker login ghcr.io -u "${USUARIO_GHCR:-evproyectos}" --password-stdin >/dev/null
fi
cd "$AQUI"
docker compose --env-file "$ENV" -f compose.yml pull --quiet monitoreo datos emisor caddy db
docker compose --env-file "$ENV" -f compose.yml up -d --remove-orphans
docker image prune -f >/dev/null

log "listo: https://$DOMINIO"
