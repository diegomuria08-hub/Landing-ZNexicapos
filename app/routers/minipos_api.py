import re
from datetime import datetime, timedelta
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from sqlalchemy import func
from app.database import get_db
from app import models, schemas
from app.services.time_service import get_realtime_caracas_now

router = APIRouter(prefix="/api/v1/minipos", tags=["API Consumo App miniPOS"])


@router.get("/access-check/{phone}", response_model=schemas.AccesoMiniposOut)
def check_access(phone: str, db: Session = Depends(get_db)):
    """
    Verificar acceso de un cliente (por teléfono o correo) a la app miniPOS.
    Ejecuta corte automático del servicio si la fecha de vencimiento (ciclo de 30 días) ya se cumplió.
    """
    phone_query = phone.strip()
    now_caracas = get_realtime_caracas_now()

    usuario = db.query(models.Usuario).filter(
        (func.lower(models.Usuario.telefono) == phone_query.lower()) |
        (func.lower(models.Usuario.email) == phone_query.lower())
    ).first()

    # Fallback de búsqueda por últimos 10 dígitos numéricos si enviaron formato internacional (+58412... vs 0412...)
    if not usuario:
        digits_only = re.sub(r"\D", "", phone_query)
        if len(digits_only) >= 10:
            last10 = digits_only[-10:]
            usuario = db.query(models.Usuario).filter(
                models.Usuario.telefono.like(f"%{last10}")
            ).first()

    target_phone = usuario.telefono if usuario else phone_query
    record = db.query(models.AccesoMiniposApi).filter(
        func.lower(models.AccesoMiniposApi.telefono) == target_phone.lower()
    ).first()

    # Si el usuario está registrado
    if usuario:
        # 1. Sumar todos los lotes de Números de Control (Folios) aprobados (sin cortes por fecha)
        approved_subs = db.query(models.Suscripcion).filter(
            models.Suscripcion.usuario_id == usuario.id,
            models.Suscripcion.estado == "aprobado"
        ).order_by(models.Suscripcion.id.desc()).all()

        active_sub = approved_subs[0] if approved_subs else None
        total_folios = sum((s.folios_incluidos or 0) for s in approved_subs)
        fecha_fin = None
        esta_vencido = False

        # 2. Solo si el usuario fue bloqueado explícitamente por administración
        if usuario.esta_bloqueado:
            estado_corte = "suspendido"
            msg = (
                usuario.motivo_bloqueo
                or "Cuenta suspendida por administración."
            )

            if record:
                record.acceso_concedido = False
                record.esta_bloqueado = True
                record.estado = estado_corte
                record.plan_activo = "ninguno"
                record.mensaje_bloqueo = msg
                if fecha_fin:
                    record.fecha_expiracion = fecha_fin
                record.ultima_sincronizacion = now_caracas
                db.commit()
                db.refresh(record)
                return record
            else:
                new_rec = models.AccesoMiniposApi(
                    telefono=usuario.telefono,
                    acceso_concedido=False,
                    esta_bloqueado=True,
                    estado=estado_corte,
                    plan_activo="ninguno",
                    mensaje_bloqueo=msg,
                    fecha_expiracion=fecha_fin,
                    ultima_sincronizacion=now_caracas
                )
                db.add(new_rec)
                db.commit()
                db.refresh(new_rec)
                return new_rec

        # 3. La app es gratuita y no se corta por fecha: acceso concedido mientras no esté bloqueado por admin
        effective_folios = max(total_folios, (record.folios_incluidos or 0) if record else 0)
        plan_code_resp = active_sub.codigo_plan if active_sub else ((record.plan_activo if record and record.plan_activo and record.plan_activo != "ninguno" else "FREE"))
        if record:
            record.acceso_concedido = True
            record.esta_bloqueado = False
            record.estado = "activo"
            record.plan_activo = plan_code_resp
            record.folios_incluidos = effective_folios
            record.mensaje_bloqueo = ""
            record.fecha_expiracion = None
            record.ultima_sincronizacion = now_caracas
            db.commit()
            db.refresh(record)
            return record
        else:
            new_rec = models.AccesoMiniposApi(
                telefono=usuario.telefono,
                acceso_concedido=True,
                esta_bloqueado=False,
                estado="activo",
                plan_activo=plan_code_resp,
                folios_incluidos=effective_folios,
                mensaje_bloqueo="",
                fecha_expiracion=None,
                ultima_sincronizacion=now_caracas
            )
            db.add(new_rec)
            db.commit()
            db.refresh(new_rec)
            return new_rec

    # Si no existe el usuario en el sistema
    return models.AccesoMiniposApi(
        telefono=phone_query,
        acceso_concedido=False,
        esta_bloqueado=True,
        estado="bloqueado",
        plan_activo="ninguno",
        mensaje_bloqueo="Cuenta no registrada en ZNexica POS. Regístrate en la web y elige tu plan mensual (Beginner, Pro o Ultra).",
        fecha_expiracion=None,
        ultima_sincronizacion=now_caracas
    )
