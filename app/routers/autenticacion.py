import os
import secrets
import hashlib
import logging
import urllib.parse
from datetime import datetime, timedelta
from pathlib import Path
from dotenv import load_dotenv
from sqlalchemy import func
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session
from app.database import get_db
from app import models, schemas, security

router = APIRouter(prefix="/api/autenticacion", tags=["Autenticación"])

logger = logging.getLogger("autenticacion")

ENV_PATH = Path(__file__).resolve().parent.parent.parent / ".env"
load_dotenv(dotenv_path=ENV_PATH, override=True)


def get_initial_admins():
    """Obtener únicamente las 2 cuentas oficiales de administradores desde variables de entorno."""
    if ENV_PATH.exists():
        load_dotenv(dotenv_path=ENV_PATH, override=True)
    admins = [
        (os.getenv("ADMIN_USERNAME", "").strip(), os.getenv("ADMIN_PASSWORD", ""), "Administrador Principal"),
        (os.getenv("ADMIN2_USERNAME", "").strip(), os.getenv("ADMIN2_PASSWORD", ""), "Segundo Administrador"),
    ]
    return admins


def ensure_admin_exists(db: Session):
    """Asegurar que existan únicamente los 2 administradores autorizados con contraseñas en Bcrypt."""
    allowed_admin_usernames = set()
    for admin_user, admin_pass, full_name in get_initial_admins():
        if not admin_user or not admin_pass:
            continue
        allowed_admin_usernames.add(admin_user.lower())
        admin = db.query(models.Usuario).filter(
            func.lower(models.Usuario.telefono) == admin_user.lower()
        ).first()
        admin_hash = security.get_password_hash(admin_pass)
        if not admin:
            admin = models.Usuario(
                nombre_completo=full_name,
                telefono=admin_user,
                password_hash=admin_hash,
                rol="admin",
                esta_bloqueado=False
            )
            db.add(admin)
            db.commit()
        else:
            if not security.verify_password(admin_pass, admin.password_hash) or not admin.password_hash.startswith(("$2b$", "$2a$", "$2y$")):
                admin.password_hash = admin_hash
                db.commit()

    # Eliminar cualquier cuenta admin extra no autorizada (ej. antiguo Admin3)
    if len(allowed_admin_usernames) >= 2:
        extra_admins = db.query(models.Usuario).filter(
            models.Usuario.rol == "admin",
            ~func.lower(models.Usuario.telefono).in_(list(allowed_admin_usernames))
        ).all()
        if extra_admins:
            for extra in extra_admins:
                db.delete(extra)
            db.commit()


@router.post("/register", response_model=schemas.Token)
def register(user_in: schemas.RegistroUsuario, db: Session = Depends(get_db)):
    """
    Registro de nuevo cliente en la landing page.
    Genera hash Bcrypt con Sal para la base de datos local y despacha la contraseña en memoria
    hacia la API externa de la App para evitar Doble Encriptación en el dispositivo móvil.
    """
    ensure_admin_exists(db)

    phone_clean = user_in.telefono.strip()
    existing_user = db.query(models.Usuario).filter(
        func.lower(models.Usuario.telefono) == phone_clean.lower()
    ).first()
    if existing_user:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Este número de teléfono ya está registrado. Inicia sesión con tu contraseña."
        )

    email_clean = user_in.email.strip().lower() if user_in.email else None
    if email_clean:
        existing_email = db.query(models.Usuario).filter(func.lower(models.Usuario.email) == email_clean).first()
        if existing_email:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Ya existe una cuenta registrada con este correo electrónico. Inicia sesión con tus credenciales."
            )

    # Contraseña original en memoria RAM para el aprovisionamiento
    raw_password = user_in.password
    # Hash seguro con Sal (costo 12) para la base de datos local + sobre cifrado AES-256-GCM para reintentos
    secure_hash = security.get_password_hash(raw_password)
    encrypted_prov = security.encrypt_provisioning_secret(raw_password)

    empresa_clean = user_in.nombre_empresa.strip() if user_in.nombre_empresa else f"Negocio de {user_in.nombre_completo.strip()}"
    target_email = email_clean or f"{phone_clean}@minipos-user.com"

    usuario = models.Usuario(
        nombre_completo=user_in.nombre_completo.strip(),
        nombre_empresa=empresa_clean,
        email=target_email,
        telefono=phone_clean,
        password_hash=secure_hash,
        prov_cipher=encrypted_prov,
        rol="cliente",
        esta_bloqueado=False
    )
    db.add(usuario)
    db.commit()
    db.refresh(usuario)

    # Determinar el plan exacto elegido por el cliente al registrarse (STARTER 1.200 F o PRO 5.000 F)
    from datetime import timedelta
    from app.services.provisioning import provision_tenant_sync, ProvisioningConflictError
    from app.services.time_service import get_realtime_caracas_now
    from app.routers.suscripciones import PLANS_INFO

    requested_plan_key = (user_in.codigo_plan or "STARTER").strip().upper()
    selected_plan_meta = PLANS_INFO.get(requested_plan_key, PLANS_INFO["STARTER"])
    chosen_code = selected_plan_meta["code"]
    chosen_name = selected_plan_meta["name"]
    chosen_price = selected_plan_meta["price"]
    chosen_folios = selected_plan_meta.get("folios", 1200)
    remote_plan_code = selected_plan_meta.get("remote_plan", "PRO")

    now_caracas = get_realtime_caracas_now()
    # Folios sin vencimiento por calendario
    cycle_end = None

    tenant_co_id = None
    tenant_adm_id = None
    tenant_pl_id = None
    prov_status = "pendiente"
    prov_error = None

    try:
        remote_resp = provision_tenant_sync(
            company_name=empresa_clean,
            admin_name=usuario.nombre_completo,
            admin_email=target_email,
            admin_password=raw_password,
            plan_code=remote_plan_code
        )
        data_body = remote_resp.get("data", {})
        tenant_co_id = (data_body.get("company") or {}).get("id")
        tenant_adm_id = (data_body.get("admin") or {}).get("id")
        tenant_pl_id = (data_body.get("plan") or {}).get("id")
        prov_status = "exitoso"
    except ProvisioningConflictError as ce:
        prov_status = "exitoso"
        prov_error = f"Cuenta ya registrada en el producto: {ce.message}"
    except Exception as exc:
        prov_status = "fallido_conexion"
        prov_error = str(exc)

    # Registrar la suscripción inicial con el combo de Folios exacto que el cliente seleccionó
    sub_inicial = models.Suscripcion(
        usuario_id=usuario.id,
        codigo_plan=chosen_code,
        nombre_plan=chosen_name,
        monto_usd=chosen_price,
        folios_incluidos=chosen_folios,
        metodo_pago="Registro Web",
        referencia_ultimos4="REGISTRO",
        estado="pendiente",
        tiene_web=True,
        acepto_disclaimer_web=True,
        fecha_inicio=now_caracas,
        fecha_fin=cycle_end,
        creado_en=now_caracas,
        tenant_company_id=tenant_co_id,
        tenant_admin_id=tenant_adm_id,
        tenant_plan_id=tenant_pl_id,
        tenant_provisioning_status=prov_status,
        tenant_error_detail=prov_error,
        tenant_provisioned_at=now_caracas if prov_status == "exitoso" else None
    )
    db.add(sub_inicial)

    # El acceso permanece bloqueado hasta confirmar el pago del combo de Folios elegido
    usuario.esta_bloqueado = True
    usuario.motivo_bloqueo = f"Cuenta registrada en {chosen_name}. Completa y verifica tu pago para activar tus folios en ZNexicaPos."

    # Sincronizar en AccesoMiniposApi guardando el plan y folios elegidos
    access_record = db.query(models.AccesoMiniposApi).filter(
        func.lower(models.AccesoMiniposApi.telefono) == phone_clean
    ).first()
    if not access_record:
        access_record = models.AccesoMiniposApi(
            telefono=phone_clean,
            acceso_concedido=False,
            plan_activo=chosen_code,
            folios_incluidos=chosen_folios,
            esta_bloqueado=True,
            estado="pendiente",
            mensaje_bloqueo=f"Debes contar con tu {chosen_name} aprobado y activo para ingresar al sistema.",
            fecha_expiracion=cycle_end,
            ultima_sincronizacion=now_caracas
        )
        db.add(access_record)
    else:
        access_record.plan_activo = chosen_code
        access_record.folios_incluidos = chosen_folios
        access_record.acceso_concedido = False
        access_record.esta_bloqueado = True
        access_record.estado = "pendiente"
        access_record.mensaje_bloqueo = f"Debes contar con tu {chosen_name} aprobado y activo para ingresar al sistema."
        access_record.fecha_expiracion = cycle_end
        access_record.ultima_sincronizacion = now_caracas

    db.commit()

    # BLOQUEAR INMEDIATAMENTE EN LA APP MÓVIL (INACTIVE) HASTA APROBAR EL PAGO DEL PLAN
    if prov_status == "exitoso":
        from app.services.provisioning import sync_app_access
        sync_app_access(
            db,
            usuario,
            active=False,
            reason=f"Cuenta registrada en {chosen_code} pendiente de pago."
        )

    token = security.create_access_token(data={"sub": usuario.telefono, "role": usuario.rol})
    return {"access_token": token, "token_type": "bearer", "user": usuario}


@router.post("/login", response_model=schemas.Token)
def login(login_in: schemas.LoginUsuario, db: Session = Depends(get_db)):
    """Login para clientes (por teléfono o correo electrónico) y administradores."""
    ensure_admin_exists(db)

    username_clean = login_in.telefono_o_usuario.strip()
    usuario = db.query(models.Usuario).filter(
        (func.lower(models.Usuario.telefono) == username_clean.lower()) |
        (func.lower(models.Usuario.email) == username_clean.lower())
    ).first()

    if not usuario:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Usuario o contraseña incorrectos."
        )

    if not security.verify_password(login_in.password, usuario.password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Usuario o contraseña incorrectos."
        )

    # Auto-migrar a hash Bcrypt con Sal y mantener sobre cifrado AES-256 para clientes
    db_updated = False
    if not usuario.password_hash.startswith(("$2b$", "$2a$", "$2y$")):
        usuario.password_hash = security.get_password_hash(login_in.password)
        db_updated = True
    if usuario.rol == "cliente":
        usuario.prov_cipher = security.encrypt_provisioning_secret(login_in.password)
        db_updated = True
    if db_updated:
        db.commit()
        db.refresh(usuario)

    # Entrega directa de token JWT (credenciales estándar sin 2FA)
    token = security.create_access_token(data={"sub": usuario.telefono, "role": usuario.rol})
    return {"access_token": token, "token_type": "bearer", "user": usuario, "requires_2fa": False}


@router.get("/me", response_model=schemas.UsuarioOut)
def get_me(current_user: models.Usuario = Depends(security.require_current_user)):
    """Obtener datos del usuario autenticado actual."""
    return current_user
