import os
import re
import shutil
import uuid
from typing import List, Optional
from datetime import datetime, timedelta
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form, status
from sqlalchemy.orm import Session
from sqlalchemy import func
from app.database import get_db
from app import models, schemas, security
from app.services.provisioning import (
    provision_tenant_sync,
    ProvisioningError,
    ProvisioningConflictError,
    ProvisioningValidationError
)
from app.services.time_service import get_realtime_caracas_now

router = APIRouter(prefix="/api/suscripciones", tags=["Suscripciones y Pagos"])

UPLOAD_DIR = "static/uploads"
os.makedirs(UPLOAD_DIR, exist_ok=True)

# Catálogo Oficial ZNexicaPos — Combos de Folios (Números de Control que NO caducan)
# El calendario no factura. Tú sí. Cada folio permanece disponible hasta que TÚ lo facturas.
PLANS_INFO = {
    "STARTER": {
        "name": "Plan Starter (1.200 Folios Sin Vencimiento)",
        "price": 180.0,
        "has_web": True,
        "code": "STARTER",
        "remote_plan": "BASIC",
        "folios": 1200,
    },
    "PRO": {
        "name": "Plan Pro (5.000 Folios Sin Vencimiento)",
        "price": 500.0,
        "has_web": True,
        "code": "PRO",
        "remote_plan": "PRO",
        "folios": 5000,
    },
    # Compatibilidad hacia atrás
    "STARTED": {
        "name": "Plan Starter (1.200 Folios Sin Vencimiento)",
        "price": 180.0,
        "has_web": True,
        "code": "STARTER",
        "remote_plan": "BASIC",
        "folios": 1200,
    },
    "BEGINNER": {
        "name": "Plan Starter (1.200 Folios Sin Vencimiento)",
        "price": 180.0,
        "has_web": True,
        "code": "STARTER",
        "remote_plan": "BASIC",
        "folios": 1200,
    },
    "BASIC": {
        "name": "Plan Starter (1.200 Folios Sin Vencimiento)",
        "price": 180.0,
        "has_web": True,
        "code": "STARTER",
        "remote_plan": "BASIC",
        "folios": 1200,
    },
    "FREE": {
        "name": "Plan Starter (1.200 Folios Sin Vencimiento)",
        "price": 180.0,
        "has_web": True,
        "code": "STARTER",
        "remote_plan": "BASIC",
        "folios": 1200,
    },
    "ULTRA": {
        "name": "Plan Pro (5.000 Folios Sin Vencimiento)",
        "price": 500.0,
        "has_web": True,
        "code": "PRO",
        "remote_plan": "PRO",
        "folios": 5000,
    },
    "NC_500": {
        "name": "Plan Starter (1.200 Folios Sin Vencimiento)",
        "price": 180.0,
        "has_web": True,
        "code": "STARTER",
        "remote_plan": "BASIC",
        "folios": 1200,
    },
    "NC_1000": {
        "name": "Plan Starter (1.200 Folios Sin Vencimiento)",
        "price": 180.0,
        "has_web": True,
        "code": "STARTER",
        "remote_plan": "BASIC",
        "folios": 1200,
    },
    "NC_2500": {
        "name": "Plan Pro (5.000 Folios Sin Vencimiento)",
        "price": 500.0,
        "has_web": True,
        "code": "PRO",
        "remote_plan": "PRO",
        "folios": 5000,
    },
}


@router.post("/submit", response_model=schemas.SuscripcionOut)
async def submit_payment(
    plan_code: str = Form(...),
    payment_method: str = Form(...),
    payment_method_id: Optional[int] = Form(None),
    reference_last4: str = Form(...),
    full_name: str = Form(...),
    phone: str = Form(...),
    company_name: Optional[str] = Form(""),
    email: Optional[str] = Form(None),
    password: Optional[str] = Form(None),
    proof_file: Optional[UploadFile] = File(None),
    db: Session = Depends(get_db),
    current_user: Optional[models.Usuario] = Depends(security.get_current_user)
):
    """Registrar pago o activación de suscripción de un cliente y aprovisionar en la API externa."""
    plan_key = plan_code.strip().upper()
    if plan_key not in PLANS_INFO:
        raise HTTPException(status_code=400, detail="Plan no válido seleccionado.")

    plan_meta = PLANS_INFO[plan_key]
    official_code = plan_meta["code"]
    remote_plan_code = plan_meta.get("remote_plan", "PRO")

    # El medio debe seguir activo en la base de datos; no aceptar títulos inventados
    # ni métodos que el administrador ya desactivó o eliminó.
    payment_method_query = db.query(models.MetodoPago).filter(
        models.MetodoPago.esta_activo.is_(True)
    )
    if payment_method_id is not None:
        selected_payment_method = payment_method_query.filter(
            models.MetodoPago.id == payment_method_id
        ).first()
    else:
        # Compatibilidad temporal con clientes que aún envían solo el título.
        selected_payment_method = payment_method_query.filter(
            models.MetodoPago.titulo == payment_method.strip()
        ).first()
    if not selected_payment_method:
        raise HTTPException(status_code=400, detail="El método de pago seleccionado ya no está disponible. Actualiza la página y elige uno activo.")

    payment_reference = (reference_last4 or "").strip()
    if not payment_reference or payment_reference == "PAGO-WEB":
        raise HTTPException(status_code=400, detail="Completa los datos de referencia del pago.")
    if selected_payment_method.tipo_metodo != "efectivo" and proof_file is None:
        raise HTTPException(status_code=400, detail="Adjunta el comprobante de pago para el método seleccionado.")

    # Validar correo
    clean_email = email.strip().lower() if (email and email.strip()) else None

    # Buscar usuario existente si no venía en el token
    if not current_user:
        current_user = db.query(models.Usuario).filter(
            func.lower(models.Usuario.telefono) == phone.strip().lower()
        ).first()
        if not current_user and clean_email:
            current_user = db.query(models.Usuario).filter(
                func.lower(models.Usuario.email) == clean_email
            ).first()

    # Determinar la contraseña original exacta del usuario (desde solicitud o sobre cifrado AES-256)
    supplied_pw = password if (password and password.strip() and not password.startswith("$2")) else None
    decrypted_pw = security.decrypt_provisioning_secret(current_user.prov_cipher) if current_user else None
    stored_plain_pw = (
        current_user.password_hash
        if (current_user and current_user.password_hash and not current_user.password_hash.startswith("$2"))
        else None
    )

    # Nunca inventar contraseñas: si no hay credencial real del cliente, pedir re-autenticación limpia
    raw_password = supplied_pw or decrypted_pw or stored_plain_pw
    if not raw_password:
        raise HTTPException(
            status_code=400,
            detail="Tu sesión requiere revalidar tu contraseña para vincular ZNexica POS. Pulsa 'Cambiar Cuenta', inicia sesión de nuevo y confirma el pago."
        )

    if not clean_email:
        if current_user and current_user.email:
            clean_email = current_user.email.strip().lower()
        else:
            clean_email = f"{phone.strip()}@minipos-user.com"

    # Crear o sincronizar datos del usuario en nuestra BD (Bcrypt + sobre AES-256-GCM)
    if not current_user:
        current_user = models.Usuario(
            nombre_completo=full_name.strip(),
            nombre_empresa=company_name.strip() if company_name else f"Negocio de {full_name.strip()}",
            email=clean_email,
            telefono=phone.strip(),
            password_hash=security.get_password_hash(raw_password),
            prov_cipher=security.encrypt_provisioning_secret(raw_password),
            rol="cliente",
            esta_bloqueado=False
        )
        db.add(current_user)
        db.commit()
        db.refresh(current_user)
    else:
        if full_name and full_name.strip() and current_user.nombre_completo != full_name.strip():
            current_user.nombre_completo = full_name.strip()
        if company_name and company_name.strip():
            current_user.nombre_empresa = company_name.strip()
        if clean_email and not current_user.email:
            current_user.email = clean_email
        # Asegurar que la contraseña guardada en BD esté hasheada con Bcrypt + Sal y respaldada en AES-256
        if supplied_pw or not current_user.password_hash.startswith(("$2b$", "$2a$", "$2y$")):
            current_user.password_hash = security.get_password_hash(raw_password)
        current_user.prov_cipher = security.encrypt_provisioning_secret(raw_password)
        db.commit()
        db.refresh(current_user)

    # Manejo de comprobante
    saved_file_path = None
    if proof_file:
        file_ext = os.path.splitext(proof_file.filename)[1] or ".jpg"
        unique_filename = f"{uuid.uuid4().hex}_{phone.strip()}{file_ext}"
        target_path = os.path.join(UPLOAD_DIR, unique_filename)
        with open(target_path, "wb") as buffer:
            shutil.copyfileobj(proof_file.file, buffer)
        saved_file_path = f"/static/uploads/{unique_filename}"

    # Todo combo de folios requiere verificación de pago y aprobación antes de habilitar acceso
    initial_status = "pendiente"

    realtime_now = get_realtime_caracas_now()
    # Los folios no vencen por calendario
    cycle_end = None
    folios_count = plan_meta.get("folios", 1200)

    # Si el usuario acaba de registrarse y tiene una solicitud preliminar "REGISTRO" pendiente,
    # la actualizamos con el plan exacto que escogió y su comprobante real para no duplicar filas.
    suscripcion = db.query(models.Suscripcion).filter(
        models.Suscripcion.usuario_id == current_user.id,
        models.Suscripcion.estado == "pendiente",
        models.Suscripcion.referencia_ultimos4 == "REGISTRO"
    ).order_by(models.Suscripcion.id.desc()).first()

    if suscripcion:
        suscripcion.codigo_plan = official_code
        suscripcion.nombre_plan = plan_meta["name"]
        suscripcion.monto_usd = plan_meta["price"]
        suscripcion.folios_incluidos = folios_count
        suscripcion.metodo_pago = selected_payment_method.titulo
        suscripcion.referencia_ultimos4 = payment_reference
        if saved_file_path:
            suscripcion.ruta_comprobante = saved_file_path
        suscripcion.estado = initial_status
        suscripcion.tiene_web = plan_meta["has_web"]
        suscripcion.fecha_inicio = realtime_now
        suscripcion.fecha_fin = cycle_end
        suscripcion.creado_en = realtime_now
    else:
        suscripcion = models.Suscripcion(
            usuario_id=current_user.id,
            codigo_plan=official_code,
            nombre_plan=plan_meta["name"],
            monto_usd=plan_meta["price"],
            folios_incluidos=folios_count,
            metodo_pago=selected_payment_method.titulo,
            referencia_ultimos4=payment_reference,
            ruta_comprobante=saved_file_path,
            estado=initial_status,
            tiene_web=plan_meta["has_web"],
            acepto_disclaimer_web=True,
            fecha_inicio=realtime_now,
            fecha_fin=cycle_end,
            creado_en=realtime_now
        )
        db.add(suscripcion)

    db.commit()
    db.refresh(suscripcion)

    # Aprovisionar las credenciales originales del cliente en la API externa del producto (miniPOS)
    # enviando el plan equivalente remoto (BASIC para Beginner, PRO para Pro/Ultra) mientras la BD local guarda BEGINNER/PRO/ULTRA.
    empresa = current_user.nombre_empresa or company_name or f"Negocio de {current_user.nombre_completo}"
    try:
        remote_resp = provision_tenant_sync(
            company_name=empresa,
            admin_name=current_user.nombre_completo,
            admin_email=current_user.email or clean_email,
            admin_password=raw_password,
            plan_code=remote_plan_code
        )
        data_body = remote_resp.get("data", {})
        suscripcion.tenant_company_id = data_body.get("company", {}).get("id")
        suscripcion.tenant_admin_id = data_body.get("admin", {}).get("id")
        suscripcion.tenant_plan_id = data_body.get("plan", {}).get("id")
        suscripcion.tenant_provisioning_status = "exitoso"
        suscripcion.tenant_error_detail = None
        suscripcion.tenant_provisioned_at = realtime_now
    except ProvisioningConflictError as ce:
        suscripcion.tenant_provisioning_status = "exitoso"
        suscripcion.tenant_error_detail = f"Cuenta ya registrada en el producto: {ce.message}"
        suscripcion.tenant_provisioned_at = realtime_now
    except ProvisioningValidationError as ve:
        suscripcion.tenant_provisioning_status = "fallido_validacion"
        suscripcion.tenant_error_detail = ve.message
        db.commit()
        raise HTTPException(status_code=400, detail=ve.message)
    except Exception as e:
        suscripcion.tenant_provisioning_status = "fallido_conexion"
        suscripcion.tenant_error_detail = str(e)

    # Sincronizar control de acceso miniPOS guardando el plan elegido por el usuario
    access_record = db.query(models.AccesoMiniposApi).filter(
        func.lower(models.AccesoMiniposApi.telefono) == current_user.telefono.lower()
    ).first()

    if not access_record:
        access_record = models.AccesoMiniposApi(
            telefono=current_user.telefono,
            acceso_concedido=(initial_status == "aprobado"),
            plan_activo=official_code,
            folios_incluidos=folios_count,
            esta_bloqueado=(initial_status != "aprobado"),
            estado="activo" if initial_status == "aprobado" else "pendiente",
            mensaje_bloqueo="" if initial_status == "aprobado" else f"Tu pago para el {plan_meta['name']} está pendiente de verificación por el administrador.",
            fecha_expiracion=cycle_end,
            ultima_sincronizacion=realtime_now
        )
        db.add(access_record)
    else:
        access_record.plan_activo = official_code
        access_record.folios_incluidos = folios_count
        if initial_status == "aprobado":
            access_record.acceso_concedido = True
            access_record.esta_bloqueado = False
            access_record.estado = "activo"
            access_record.mensaje_bloqueo = ""
            access_record.fecha_expiracion = cycle_end
            access_record.ultima_sincronizacion = realtime_now
            current_user.esta_bloqueado = False
            current_user.motivo_bloqueo = ""
        else:
            if not access_record.acceso_concedido:
                access_record.esta_bloqueado = True
                access_record.estado = "pendiente"
                access_record.mensaje_bloqueo = f"Tu pago para el {plan_meta['name']} está pendiente de verificación por el administrador."
                access_record.ultima_sincronizacion = realtime_now

    db.commit()
    db.refresh(suscripcion)

    # BLOQUEAR ACCESO EN LA APP (INACTIVE) HASTA QUE EL ADMINISTRADOR APRUEBE EL PAGO
    if initial_status != "aprobado":
        current_user.esta_bloqueado = True
        current_user.motivo_bloqueo = f"Suscripción al {plan_meta['name']} pendiente de verificación y aprobación por el administrador."
        db.commit()
        if suscripcion.tenant_provisioning_status == "exitoso":
            from app.services.provisioning import sync_app_access
            sync_app_access(
                db,
                current_user,
                active=False,
                reason=f"Suscripción {official_code} pendiente de aprobación."
            )

    return suscripcion


@router.get("/mis-suscripciones", response_model=List[schemas.SuscripcionOut])
def get_my_subscriptions(
    current_user: models.Usuario = Depends(security.require_current_user),
    db: Session = Depends(get_db)
):
    """Obtener historial de suscripciones del usuario autenticado."""
    suscripciones = db.query(models.Suscripcion).filter(
        models.Suscripcion.usuario_id == current_user.id
    ).order_by(models.Suscripcion.id.desc()).all()
    return suscripciones
