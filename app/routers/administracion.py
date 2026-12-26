import os
import urllib.parse
from typing import List, Optional
from datetime import datetime, timedelta
from fastapi import APIRouter, Body, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session
from app.database import get_db
from app import models, schemas, security
from app.services.time_service import get_realtime_caracas_now
from app.services.provisioning import sync_app_access

router = APIRouter(prefix="/api/admin", tags=["Administración"])


# ────────────────────────────────────────────────────
# GESTIÓN DE SUSCRIPCIONES (Admin)
# ────────────────────────────────────────────────────

@router.get("/suscripciones", response_model=List[schemas.SuscripcionOut])
def get_all_subscriptions(
    db: Session = Depends(get_db),
    admin_user: models.Usuario = Depends(security.require_admin)
):
    """Listar todas las suscripciones/pagos registrados."""
    subs = db.query(models.Suscripcion).order_by(models.Suscripcion.id.desc()).all()
    return subs


@router.put("/suscripciones/{sub_id}/estado", response_model=schemas.SuscripcionOut)
def update_subscription_status(
    sub_id: int,
    status_update: schemas.ActualizarEstadoSuscripcion,
    db: Session = Depends(get_db),
    admin_user: models.Usuario = Depends(security.require_admin)
):
    """Aprobar, rechazar o poner pendiente una suscripción."""
    sub = db.query(models.Suscripcion).filter(models.Suscripcion.id == sub_id).first()
    if not sub:
        raise HTTPException(status_code=404, detail="Suscripción no encontrada.")

    new_status = status_update.status.lower()
    if new_status not in ["aprobado", "rechazado", "pendiente"]:
        raise HTTPException(status_code=400, detail="Estado de pago no válido.")

    now_caracas = get_realtime_caracas_now()
    # Los folios no vencen por calendario (fecha_fin = None)
    cycle_end = None

    sub.estado = new_status
    if new_status == "aprobado":
        sub.fecha_inicio = now_caracas
        sub.fecha_fin = cycle_end

    # Actualizar estado de acceso del usuario
    usuario = db.query(models.Usuario).filter(models.Usuario.id == sub.usuario_id).first()
    sync_ok_flag = True
    sync_msg_detail = ""

    if usuario:
        if new_status == "aprobado":
            usuario.esta_bloqueado = False
            usuario.motivo_bloqueo = ""

            # Reintentar aprovisionamiento en la API externa descifrando AES-256-GCM en RAM si antes falló o faltaba tenant_company_id
            decrypted_pw = security.decrypt_provisioning_secret(usuario.prov_cipher)
            legacy_plain_pw = (
                usuario.password_hash
                if (usuario.password_hash and not usuario.password_hash.startswith("$2"))
                else None
            )
            admin_pass = decrypted_pw or legacy_plain_pw

            if (sub.tenant_provisioning_status != "exitoso" or not sub.tenant_company_id) and admin_pass:
                from app.services.provisioning import provision_tenant_sync, ProvisioningConflictError
                empresa = usuario.nombre_empresa or f"Negocio de {usuario.nombre_completo}"
                email_admin = usuario.email or f"{usuario.telefono}@minipos-user.com"
                raw_code = (sub.codigo_plan or "PRO").strip().upper()
                plan_to_provision = "BASIC" if raw_code in ("STARTER", "STARTED", "BEGINNER", "BASIC", "FREE") else "PRO"
                try:
                    remote_resp = provision_tenant_sync(
                        company_name=empresa,
                        admin_name=usuario.nombre_completo,
                        admin_email=email_admin,
                        admin_password=admin_pass,
                        plan_code=plan_to_provision
                    )
                    data_body = remote_resp.get("data", {})
                    sub.tenant_company_id = data_body.get("company", {}).get("id")
                    sub.tenant_admin_id = data_body.get("admin", {}).get("id")
                    sub.tenant_plan_id = data_body.get("plan", {}).get("id")
                    sub.tenant_provisioning_status = "exitoso"
                    sub.tenant_error_detail = None
                    sub.tenant_provisioned_at = now_caracas
                except ProvisioningConflictError as ce:
                    sub.tenant_provisioning_status = "exitoso"
                    sub.tenant_error_detail = f"Cuenta ya existente en el producto: {ce.message}"
                    sub.tenant_provisioned_at = now_caracas
                except Exception as e:
                    sub.tenant_provisioning_status = "fallido"
                    sub.tenant_error_detail = str(e)
                    sync_ok_flag = False
                    sync_msg_detail = str(e)
        elif new_status == "rechazado":
            usuario.esta_bloqueado = True
            usuario.motivo_bloqueo = "Pago de suscripción mensual rechazado por el administrador. Regulariza tu pago para activar el acceso."
            db.query(models.SesionDispositivo).filter(
                models.SesionDispositivo.usuario_id == usuario.id
            ).update({"esta_activo": False})

        # Acumular total de folios aprobados del cliente en AccesoMiniposApi (sin corte por fecha)
        db.flush()
        approved_subs = db.query(models.Suscripcion).filter(
            models.Suscripcion.usuario_id == usuario.id,
            models.Suscripcion.estado == "aprobado"
        ).all()
        total_folios_aprobados = sum((s.folios_incluidos or 0) for s in approved_subs)

        access_rec = db.query(models.AccesoMiniposApi).filter(
            models.AccesoMiniposApi.telefono == usuario.telefono
        ).first()
        if not access_rec:
            access_rec = models.AccesoMiniposApi(
                telefono=usuario.telefono,
                acceso_concedido=True,
                esta_bloqueado=False,
                estado="activo",
                plan_activo=sub.codigo_plan if new_status == "aprobado" else "FREE",
                folios_incluidos=total_folios_aprobados,
                mensaje_bloqueo="",
                fecha_expiracion=None,
                ultima_sincronizacion=now_caracas
            )
            db.add(access_rec)
        else:
            access_rec.acceso_concedido = True
            access_rec.esta_bloqueado = False
            access_rec.estado = "activo"
            if new_status == "aprobado":
                access_rec.plan_activo = sub.codigo_plan
            access_rec.folios_incluidos = total_folios_aprobados
            access_rec.mensaje_bloqueo = ""
            access_rec.fecha_expiracion = None
            access_rec.ultima_sincronizacion = now_caracas

    db.commit()
    db.refresh(sub)

    # Sincronizar estado en la API de la App (PATCH /api/provisioning/user-status)
    if usuario and usuario.rol == "cliente":
        if new_status == "aprobado":
            ok_s, msg_s = sync_app_access(db, usuario, active=True, reason=f"Plan {sub.codigo_plan} aprobado por administración")
            if not ok_s:
                sync_ok_flag = False
                sync_msg_detail = sub.tenant_error_detail or msg_s
            elif sub.tenant_provisioning_status == "exitoso":
                sync_msg_detail = msg_s
        elif new_status in ["rechazado", "pendiente"]:
            ok_s, msg_s = sync_app_access(db, usuario, active=False, reason=f"Suscripción en estado '{new_status}' por administración")
            sync_ok_flag = ok_s
            sync_msg_detail = msg_s

    sub.sync_ok = sync_ok_flag and (sub.tenant_provisioning_status == "exitoso" if new_status == "aprobado" else True)
    sub.sync_message = sync_msg_detail or (sub.tenant_error_detail or "")
    return sub


# ────────────────────────────────────────────────────
# BLOQUEO / DESBLOQUEO DE USUARIOS
# ────────────────────────────────────────────────────

@router.put("/usuarios/{user_id}/toggle-bloqueo")
def toggle_user_block(
    user_id: int,
    db: Session = Depends(get_db),
    admin_user: models.Usuario = Depends(security.require_admin)
):
    """Alternar bloqueo/desbloqueo de un usuario."""
    usuario = db.query(models.Usuario).filter(models.Usuario.id == user_id).first()
    if not usuario:
        raise HTTPException(status_code=404, detail="Usuario no encontrado.")

    usuario.esta_bloqueado = not bool(usuario.esta_bloqueado)
    if usuario.esta_bloqueado:
        usuario.motivo_bloqueo = "Cuenta bloqueada administrativamente por falta de pago."
    else:
        usuario.motivo_bloqueo = ""

    # Sincronizar en AccesoMiniposApi
    access_rec = db.query(models.AccesoMiniposApi).filter(
        models.AccesoMiniposApi.telefono == usuario.telefono
    ).first()
    if access_rec:
        access_rec.esta_bloqueado = usuario.esta_bloqueado
        access_rec.acceso_concedido = not usuario.esta_bloqueado
        access_rec.estado = "bloqueado" if usuario.esta_bloqueado else "activo"
        access_rec.mensaje_bloqueo = usuario.motivo_bloqueo
        access_rec.ultima_sincronizacion = datetime.utcnow()

    db.commit()
    db.refresh(usuario)
    return {
        "message": f"Usuario {'bloqueado' if usuario.esta_bloqueado else 'desbloqueado'} con éxito.",
        "esta_bloqueado": usuario.esta_bloqueado,
        "user_id": usuario.id
    }


# ────────────────────────────────────────────────────
# DIRECTORIO DE CLIENTES Y GESTIÓN DE LICENCIAS
# ────────────────────────────────────────────────────

@router.get("/clientes")
def get_all_clients(
    db: Session = Depends(get_db),
    admin_user: models.Usuario = Depends(security.require_admin)
):
    """Listado permanente de clientes con corte automático por fecha de vencimiento, cálculo de ciclo mensual y estados claros."""
    clientes = db.query(models.Usuario).filter(models.Usuario.rol == "cliente").order_by(models.Usuario.id.desc()).all()
    now_caracas = get_realtime_caracas_now()
    db_dirty = False

    result = []
    for c in clientes:
        # Última suscripción del cliente
        latest_sub = db.query(models.Suscripcion).filter(
            models.Suscripcion.usuario_id == c.id
        ).order_by(models.Suscripcion.id.desc()).first()

        access_rec = db.query(models.AccesoMiniposApi).filter(
            models.AccesoMiniposApi.telefono == c.telefono
        ).first()

        plan_code = latest_sub.codigo_plan if latest_sub else (access_rec.plan_activo if (access_rec and access_rec.plan_activo and access_rec.plan_activo != "ninguno") else "STARTER")
        plan_name = latest_sub.nombre_plan if latest_sub else (f"Plan {plan_code} (Historial limpiado)" if access_rec else "Plan Starter (1.200 Folios Sin Vencimiento)")
        folios_count = (latest_sub.folios_incluidos if (latest_sub and latest_sub.folios_incluidos) else ((access_rec.folios_incluidos if access_rec and access_rec.folios_incluidos else (5000 if plan_code == "PRO" else 1200))))
        sub_estado = latest_sub.estado if latest_sub else ("aprobado" if (not c.esta_bloqueado and access_rec and access_rec.acceso_concedido) else ("aprobado" if not c.esta_bloqueado else "suspendido"))
        fecha_inicio = latest_sub.fecha_inicio if (latest_sub and latest_sub.fecha_inicio) else (c.creado_en or now_caracas)
        
        # Modelo por Lotes de Folios: no hay vencimiento por calendario ni corte automático.
        approved_subs = db.query(models.Suscripcion).filter(
            models.Suscripcion.usuario_id == c.id,
            models.Suscripcion.estado == "aprobado"
        ).all()
        lotes_aprobados_count = len(approved_subs)
        total_folios_comprados = sum((s.folios_incluidos or 0) for s in approved_subs)
        if total_folios_comprados == 0 and access_rec and access_rec.folios_incluidos:
            total_folios_comprados = access_rec.folios_incluidos
        folios_count = total_folios_comprados if total_folios_comprados > 0 else folios_count
        dias_restantes = 9999
        esta_vencido = False

        if latest_sub:
            prov_status = latest_sub.tenant_provisioning_status
            prov_err = latest_sub.tenant_error_detail or ""
        elif access_rec and access_rec.acceso_concedido:
            prov_status = "exitoso"
            prov_err = ""
        else:
            prov_status = "pendiente"
            prov_err = ""

        # Determinación transparente del estado del cliente (solo verificación de lotes y renovación):
        if sub_estado == "pendiente" and lotes_aprobados_count == 0:
            estado_servicio = "pendiente_aprobacion"
            badge_label = "Pendiente Aprobación"
            mensaje_servicio = f"{plan_name} en espera de verificación de pago."
            servicio_activo = False
        elif c.esta_bloqueado:
            estado_servicio = "suspendido"
            badge_label = "Acceso Restringido"
            mensaje_servicio = c.motivo_bloqueo or "Acceso restringido manualmente por administración."
            servicio_activo = False
        elif prov_status != "exitoso":
            estado_servicio = "error_sync_app"
            badge_label = "Pago OK • Falta Sync App"
            mensaje_servicio = f"Pendiente sincronizar en servidor App: {prov_err or 'Reintenta habilitar acceso.'}"
            servicio_activo = False
        elif sub_estado == "pendiente" and lotes_aprobados_count > 0:
            estado_servicio = "activo"
            badge_label = "Renovación Pendiente"
            mensaje_servicio = f"App gratuita activa ({total_folios_comprados:,} Folios acumulados). Nuevo lote en revisión."
            servicio_activo = True
        else:
            estado_servicio = "activo"
            badge_label = "Activo en la App"
            lote_info = f" ({lotes_aprobados_count} lotes renovados)" if lotes_aprobados_count > 1 else ""
            mensaje_servicio = f"App activa • {total_folios_comprados:,} Folios comprados{lote_info}."
            servicio_activo = True

        result.append({
            "id": c.id,
            "nombre_completo": c.nombre_completo,
            "nombre_empresa": c.nombre_empresa or f"Negocio de {c.nombre_completo}",
            "email": c.email or "",
            "telefono": c.telefono,
            "esta_bloqueado": bool(c.esta_bloqueado),
            "motivo_bloqueo": c.motivo_bloqueo or "",
            "plan_codigo": plan_code,
            "plan_nombre": plan_name,
            "folios_incluidos": folios_count,
            "sub_estado": sub_estado,
            "provisioning_status": prov_status,
            "provisioning_error": prov_err,
            "estado_servicio": estado_servicio,
            "badge_label": badge_label,
            "mensaje_servicio": mensaje_servicio,
            "fecha_inicio": fecha_inicio.strftime("%Y-%m-%d"),
            "fecha_fin": "Sin Vencimiento",
            "dias_restantes": dias_restantes,
            "esta_vencido": esta_vencido,
            "servicio_activo": servicio_activo,
            "app_concedido": bool(access_rec.acceso_concedido) if access_rec else servicio_activo
        })

    if db_dirty:
        db.commit()

    return result


@router.post("/clientes/{user_id}/suspender-servicio")
def suspend_client_service(
    user_id: int,
    db: Session = Depends(get_db),
    admin_user: models.Usuario = Depends(security.require_admin)
):
    """Corta el servicio al cliente por falta de renovación o pago. La app móvil deniega el acceso."""
    usuario = db.query(models.Usuario).filter(models.Usuario.id == user_id, models.Usuario.rol == "cliente").first()
    if not usuario:
        raise HTTPException(status_code=404, detail="Cliente no encontrado.")

    usuario.esta_bloqueado = True
    usuario.motivo_bloqueo = "Servicio suspendido por vencimiento o falta de pago de suscripción mensual. Renueva tu plan (Beginner, Pro o Ultra) para continuar operando."

    # Sincronizar en AccesoMiniposApi
    access_rec = db.query(models.AccesoMiniposApi).filter(
        models.AccesoMiniposApi.telefono == usuario.telefono
    ).first()
    if not access_rec:
        access_rec = models.AccesoMiniposApi(
            telefono=usuario.telefono,
            acceso_concedido=False,
            esta_bloqueado=True,
            estado="suspendido",
            plan_activo="ninguno",
            mensaje_bloqueo="Servicio suspendido por falta de renovación de tu plan mensual. Renueva tu suscripción para continuar.",
            ultima_sincronizacion=get_realtime_caracas_now()
        )
        db.add(access_rec)
    else:
        access_rec.acceso_concedido = False
        access_rec.esta_bloqueado = True
        access_rec.estado = "suspendido"
        access_rec.plan_activo = "ninguno"
        access_rec.mensaje_bloqueo = "Servicio suspendido por falta de renovación de tu plan mensual. Renueva tu suscripción para continuar."
        access_rec.ultima_sincronizacion = get_realtime_caracas_now()

    # Cerrar sesiones activas en dispositivos para forzar petición de login
    db.query(models.SesionDispositivo).filter(
        models.SesionDispositivo.usuario_id == usuario.id
    ).update({"esta_activo": False})

    db.commit()
    db.refresh(usuario)

    # Notificar a la API de la App para desactivar el acceso
    ok_sync, sync_msg = sync_app_access(db, usuario, active=False, reason="Suscripción mensual suspendida por administración")

    return {
        "message": f"Servicio suspendido exitosamente para {usuario.nombre_completo}. {sync_msg}",
        "cliente_id": usuario.id,
        "esta_bloqueado": True
    }


@router.post("/clientes/{user_id}/reactivar-servicio")
def reactivate_client_service(
    user_id: int,
    db: Session = Depends(get_db),
    admin_user: models.Usuario = Depends(security.require_admin)
):
    """Habilita o renueva el plan mensual del cliente, restaurando su acceso a la app ZNexica POS."""
    usuario = db.query(models.Usuario).filter(models.Usuario.id == user_id, models.Usuario.rol == "cliente").first()
    if not usuario:
        raise HTTPException(status_code=404, detail="Cliente no encontrado.")

    usuario.esta_bloqueado = False
    usuario.motivo_bloqueo = ""

    now_caracas = get_realtime_caracas_now()
    cycle_end = None

    # Si tenía suscripción, habilitar ciclo sin vencimiento por tiempo manteniendo su plan real (STARTER / PRO)
    latest_sub = db.query(models.Suscripcion).filter(
        models.Suscripcion.usuario_id == usuario.id
    ).order_by(models.Suscripcion.id.desc()).first()

    plan_code = "STARTER"
    if latest_sub:
        latest_sub.estado = "aprobado"
        latest_sub.fecha_inicio = now_caracas
        latest_sub.fecha_fin = cycle_end
        plan_code = (latest_sub.codigo_plan or "STARTER").strip().upper()
        remote_plan_code = "BASIC" if plan_code in ("STARTER", "STARTED", "BEGINNER", "BASIC", "FREE") else "PRO"

        # Garantizar que el cliente esté aprovisionado en la App si no lo estaba (usando AES-256-GCM en RAM)
        decrypted_pw = security.decrypt_provisioning_secret(usuario.prov_cipher)
        legacy_plain_pw = (
            usuario.password_hash
            if (usuario.password_hash and not usuario.password_hash.startswith("$2"))
            else None
        )
        admin_pass = decrypted_pw or legacy_plain_pw
        if (latest_sub.tenant_provisioning_status != "exitoso" or not latest_sub.tenant_company_id) and admin_pass:
            from app.services.provisioning import provision_tenant_sync, ProvisioningConflictError
            empresa = usuario.nombre_empresa or f"Negocio de {usuario.nombre_completo}"
            email_admin = usuario.email or f"{usuario.telefono}@minipos-user.com"
            try:
                remote_resp = provision_tenant_sync(
                    company_name=empresa,
                    admin_name=usuario.nombre_completo,
                    admin_email=email_admin,
                    admin_password=admin_pass,
                    plan_code=remote_plan_code
                )
                data_body = remote_resp.get("data", {})
                latest_sub.tenant_company_id = data_body.get("company", {}).get("id")
                latest_sub.tenant_admin_id = data_body.get("admin", {}).get("id")
                latest_sub.tenant_plan_id = data_body.get("plan", {}).get("id")
                latest_sub.tenant_provisioning_status = "exitoso"
                latest_sub.tenant_error_detail = None
                latest_sub.tenant_provisioned_at = now_caracas
            except ProvisioningConflictError as ce:
                latest_sub.tenant_provisioning_status = "exitoso"
                latest_sub.tenant_error_detail = f"Cuenta ya existente en el producto: {ce.message}"
                latest_sub.tenant_provisioned_at = now_caracas
            except Exception as e:
                latest_sub.tenant_provisioning_status = "fallido"
                latest_sub.tenant_error_detail = str(e)

    # Sincronizar en AccesoMiniposApi
    access_rec = db.query(models.AccesoMiniposApi).filter(
        models.AccesoMiniposApi.telefono == usuario.telefono
    ).first()
    if not access_rec:
        access_rec = models.AccesoMiniposApi(
            telefono=usuario.telefono,
            acceso_concedido=True,
            esta_bloqueado=False,
            estado="activo",
            plan_activo=plan_code,
            mensaje_bloqueo="",
            fecha_expiracion=cycle_end,
            ultima_sincronizacion=now_caracas
        )
        db.add(access_rec)
    else:
        access_rec.acceso_concedido = True
        access_rec.esta_bloqueado = False
        access_rec.estado = "activo"
        access_rec.plan_activo = plan_code
        access_rec.mensaje_bloqueo = ""
        access_rec.fecha_expiracion = cycle_end
        access_rec.ultima_sincronizacion = now_caracas

    db.commit()
    db.refresh(usuario)

    # Notificar a la API de la App para activar el acceso
    ok_sync, sync_msg = sync_app_access(db, usuario, active=True, reason=f"Plan {plan_code} habilitado por administración")

    return {
        "message": f"Plan {plan_code} habilitado exitosamente para {usuario.nombre_completo}. Servicio activo en Web y App Móvil. {sync_msg}",
        "cliente_id": usuario.id,
        "esta_bloqueado": False
    }


@router.delete("/clientes/{user_id}")
@router.post("/clientes/{user_id}/eliminar")
def delete_client_permanently(
    user_id: int,
    payload: Optional[schemas.EliminarClienteIn] = Body(default=None),
    motivo: Optional[str] = Query(default=None),
    db: Session = Depends(get_db),
    admin_user: models.Usuario = Depends(security.require_admin)
):
    """Eliminar un cliente definitivamente de la base de datos con registro de auditoría del motivo."""
    usuario = db.query(models.Usuario).filter(models.Usuario.id == user_id, models.Usuario.rol == "cliente").first()
    if not usuario:
        raise HTTPException(status_code=404, detail="El cliente ya fue eliminado o no existe en la base de datos.")

    raw_motivo = (payload.motivo if payload and payload.motivo else motivo) or ""
    motivo_clean = raw_motivo.strip() or "Baja administrativa / Solicitud de eliminación"

    # Obtener el último lote/plan para el registro de auditoría
    latest_sub = db.query(models.Suscripcion).filter(
        models.Suscripcion.usuario_id == usuario.id
    ).order_by(models.Suscripcion.id.desc()).first()
    ultimo_plan = latest_sub.codigo_plan if latest_sub else "NC_500"

    # 1. Desactivar acceso en la App remota si existía (no bloqueante)
    try:
        sync_app_access(db, usuario, active=False, reason=f"Cuenta dada de baja: {motivo_clean}")
    except Exception:
        pass

    # 2. Registrar en la tabla de auditoría
    baja_audit = models.ClienteBajaAudit(
        cliente_id_original=usuario.id,
        nombre_completo=usuario.nombre_completo,
        telefono=usuario.telefono,
        nombre_empresa=usuario.nombre_empresa or "",
        email=usuario.email or "",
        ultimo_plan=ultimo_plan,
        motivo_eliminacion=motivo_clean,
        eliminado_por_admin=admin_user.nombre_completo or "Administrador",
        fecha_eliminacion=get_realtime_caracas_now()
    )
    db.add(baja_audit)

    # 3. Eliminar comprobantes en disco
    subs = db.query(models.Suscripcion).filter(models.Suscripcion.usuario_id == usuario.id).all()
    for s in subs:
        if s.ruta_comprobante:
            fpath = s.ruta_comprobante.lstrip("/")
            if os.path.exists(fpath):
                try:
                    os.remove(fpath)
                except Exception:
                    pass

    # 4. Eliminar suscripciones, sesiones y registro de acceso local
    db.query(models.Suscripcion).filter(models.Suscripcion.usuario_id == usuario.id).delete(synchronize_session=False)
    db.query(models.SesionDispositivo).filter(models.SesionDispositivo.usuario_id == usuario.id).delete(synchronize_session=False)
    db.query(models.AccesoMiniposApi).filter(models.AccesoMiniposApi.telefono == usuario.telefono).delete(synchronize_session=False)

    # 5. Eliminar usuario
    db.delete(usuario)
    db.commit()

    return {
        "message": f"Cliente '{baja_audit.nombre_completo}' ({baja_audit.telefono}) eliminado permanentemente.",
        "cliente_id": user_id,
        "motivo": motivo_clean
    }



# ────────────────────────────────────────────────────
# PURGA Y LIMPIEZA DE SUSCRIPCIONES
# ────────────────────────────────────────────────────

def _archive_approved_revenue(db: Session, subs_list):
    """Consolida la recaudación aprobada en FinanzasGlobales antes de limpiar el historial."""
    total_to_add = 0.0
    count_to_add = 0
    for s in subs_list:
        if s.estado == "aprobado" and (s.codigo_plan or "").upper() != "FREE" and float(s.monto_usd or 0) > 0:
            total_to_add += float(s.monto_usd or 0)
            count_to_add += 1
    if total_to_add <= 0 and count_to_add <= 0:
        return
    fin = db.query(models.FinanzasGlobales).first()
    if not fin:
        fin = models.FinanzasGlobales(
            recaudacion_archivada_usd=total_to_add,
            transacciones_archivadas=count_to_add,
            actualizado_en=get_realtime_caracas_now()
        )
        db.add(fin)
    else:
        fin.recaudacion_archivada_usd = float(fin.recaudacion_archivada_usd or 0.0) + total_to_add
        fin.transacciones_archivadas = int(fin.transacciones_archivadas or 0) + count_to_add
        fin.actualizado_en = get_realtime_caracas_now()


@router.get("/finanzas-resumen")
def get_finanzas_resumen(
    db: Session = Depends(get_db),
    admin_user: models.Usuario = Depends(security.require_admin)
):
    """Retorna la recaudación histórica archivada para mantener el KPI de ganancias intacto al vaciar historial."""
    fin = db.query(models.FinanzasGlobales).first()
    return {
        "recaudacion_archivada_usd": float(fin.recaudacion_archivada_usd or 0.0) if fin else 0.0,
        "transacciones_archivadas": int(fin.transacciones_archivadas or 0) if fin else 0,
    }


@router.delete("/suscripciones/purgar-todo")
@router.post("/suscripciones/purgar-todo")
def purge_all_subscriptions(
    db: Session = Depends(get_db),
    admin_user: models.Usuario = Depends(security.require_admin)
):
    """Purgar TODOS los registros de pago/suscripción del historial SIN apagar el servicio ni borrar ganancias ni folios."""
    all_subs = db.query(models.Suscripcion).all()
    deleted_count = len(all_subs)

    # 1. Consolidar recaudación histórica aprobada en FinanzasGlobales
    _archive_approved_revenue(db, all_subs)

    # 2. Respaldar folios acumulados y estado activo en AccesoMiniposApi antes de vaciar la vista del historial
    clientes = db.query(models.Usuario).filter(models.Usuario.rol == "cliente").all()
    now_caracas = get_realtime_caracas_now()
    for c in clientes:
        approved_for_c = [s for s in all_subs if s.usuario_id == c.id and s.estado == "aprobado"]
        if approved_for_c:
            total_c_folios = sum((s.folios_incluidos or 0) for s in approved_for_c)
            last_plan = approved_for_c[-1].codigo_plan or "STARTER"
            access_rec = db.query(models.AccesoMiniposApi).filter(
                models.AccesoMiniposApi.telefono == c.telefono
            ).first()
            if not access_rec:
                access_rec = models.AccesoMiniposApi(
                    telefono=c.telefono,
                    acceso_concedido=not bool(c.esta_bloqueado),
                    esta_bloqueado=bool(c.esta_bloqueado),
                    estado="suspendido" if c.esta_bloqueado else "activo",
                    plan_activo=last_plan,
                    folios_incluidos=total_c_folios,
                    mensaje_bloqueo=c.motivo_bloqueo or "",
                    fecha_expiracion=None,
                    ultima_sincronizacion=now_caracas
                )
                db.add(access_rec)
            else:
                access_rec.folios_incluidos = max(access_rec.folios_incluidos or 0, total_c_folios)
                if not c.esta_bloqueado:
                    access_rec.acceso_concedido = True
                    access_rec.esta_bloqueado = False
                    access_rec.estado = "activo"
                    access_rec.plan_activo = last_plan
                access_rec.ultima_sincronizacion = now_caracas

    for s in all_subs:
        if s.ruta_comprobante:
            file_path = s.ruta_comprobante.lstrip("/")
            if os.path.exists(file_path):
                try:
                    os.remove(file_path)
                except Exception:
                    pass

    db.query(models.Suscripcion).delete(synchronize_session=False)
    db.commit()
    return {
        "message": f"Historial limpiado ({deleted_count} comprobantes eliminados). Los clientes activos conservan su acceso y folios intactos.",
        "deleted_count": deleted_count
    }


@router.post("/suscripciones/limpiar-antiguos")
def cleanup_old_subscriptions(
    days: int = 7,
    db: Session = Depends(get_db),
    admin_user: models.Usuario = Depends(security.require_admin)
):
    """Eliminar registros de pago rechazados o más antiguos de N días."""
    cutoff_date = get_realtime_caracas_now() - timedelta(days=days)

    old_subs = db.query(models.Suscripcion).filter(
        (models.Suscripcion.creado_en < cutoff_date) | (models.Suscripcion.estado == "rechazado")
    ).all()
    deleted_count = len(old_subs)

    _archive_approved_revenue(db, old_subs)

    for s in old_subs:
        if s.ruta_comprobante:
            file_path = s.ruta_comprobante.lstrip("/")
            if os.path.exists(file_path):
                try:
                    os.remove(file_path)
                except Exception:
                    pass
        db.delete(s)

    db.commit()
    return {
        "message": f"Se eliminaron {deleted_count} registros de pago antiguos o rechazados.",
        "deleted_count": deleted_count
    }


@router.delete("/suscripciones/{sub_id}")
@router.post("/suscripciones/{sub_id}/eliminar")
def delete_subscription(
    sub_id: int,
    db: Session = Depends(get_db),
    admin_user: models.Usuario = Depends(security.require_admin)
):
    """Eliminar un registro de pago/suscripción específico y sincronizar estado del cliente si quedó sin lotes aprobados."""
    sub = db.query(models.Suscripcion).filter(models.Suscripcion.id == sub_id).first()
    if not sub:
        raise HTTPException(status_code=404, detail="El registro de pago ya fue eliminado.")

    target_user_id = sub.usuario_id

    if sub.ruta_comprobante:
        file_path = sub.ruta_comprobante.lstrip("/")
        if os.path.exists(file_path):
            try:
                os.remove(file_path)
            except Exception:
                pass

    # Antes de borrar el registro del historial, consolidar ganancia aprobada + conservar folios en AccesoMiniposApi
    _archive_approved_revenue(db, [sub])
    usuario = db.query(models.Usuario).filter(models.Usuario.id == target_user_id, models.Usuario.rol == "cliente").first()
    if usuario and sub.estado == "aprobado":
        access_rec = db.query(models.AccesoMiniposApi).filter(
            models.AccesoMiniposApi.telefono == usuario.telefono
        ).first()
        if access_rec:
            access_rec.folios_incluidos = max(access_rec.folios_incluidos or 0, sub.folios_incluidos or 0)
            if not usuario.esta_bloqueado:
                access_rec.acceso_concedido = True
                access_rec.esta_bloqueado = False
                access_rec.estado = "activo"

    db.delete(sub)
    db.commit()
    return {"message": f"Comprobante #{sub_id} eliminado del historial sin afectar el servicio del cliente."}


# ────────────────────────────────────────────────────
# NOTIFICACIÓN WHATSAPP
# ────────────────────────────────────────────────────

@router.get("/whatsapp-link/{sub_id}")
def generate_whatsapp_link(
    sub_id: int,
    db: Session = Depends(get_db),
    admin_user: models.Usuario = Depends(security.require_admin)
):
    """Generar enlace de WhatsApp para notificar al cliente sobre su pago."""
    sub = db.query(models.Suscripcion).filter(models.Suscripcion.id == sub_id).first()
    if not sub:
        raise HTTPException(status_code=404, detail="Suscripción no encontrada.")

    usuario = db.query(models.Usuario).filter(models.Usuario.id == sub.usuario_id).first()
    if not usuario:
        raise HTTPException(status_code=404, detail="Usuario no encontrado.")

    phone_clean = usuario.telefono.replace("-", "").replace(" ", "").replace("+", "")
    if phone_clean.startswith("0"):
        phone_clean = "58" + phone_clean[1:]

    if sub.estado == "aprobado":
        msg = (
            f"👋 Hola {usuario.nombre_completo}, ¡excelentes noticias!\n\n"
            f"Tu pago para el *{sub.nombre_plan}* en *ZNexica POS* ha sido verificado y aprobado con éxito. ✅\n\n"
            f"🚀 Tu cuenta ya está *ACTIVA* para operar desde la *Página Web y la App Móvil (APK)* de ZNexica POS.\n"
            f"¡Ya puedes ingresar con tu correo y contraseña!"
        )
    else:
        msg = (
            f"👋 Hola {usuario.nombre_completo}, te escribimos de *ZNexica POS* respecto a tu solicitud del *{sub.nombre_plan}* (Estado: {sub.estado.upper()}).\n\n"
            f"Por favor contáctanos o envía tu comprobante válido para activar tu suscripción en el sistema Web y App Móvil."
        )

    encoded_msg = urllib.parse.quote(msg)
    wa_url = f"https://api.whatsapp.com/send?phone={phone_clean}&text={encoded_msg}"

    return {"phone": usuario.telefono, "whatsapp_url": wa_url, "message": msg}


# ────────────────────────────────────────────────────
# PERFIL DEL ADMINISTRADOR (Actualización de Usuario y Clave)
# ────────────────────────────────────────────────────

@router.get("/perfil")
def get_admin_profile(
    admin_user: models.Usuario = Depends(security.require_admin)
):
    """Obtener datos del perfil del administrador autenticado."""
    return {
        "id": admin_user.id,
        "nombre_completo": admin_user.nombre_completo,
        "username": admin_user.telefono,
        "email": admin_user.email or "",
        "rol": admin_user.rol,
        "creado_en": admin_user.creado_en
    }


@router.put("/perfil")
def update_admin_profile(
    datos: schemas.ActualizarPerfilAdmin,
    db: Session = Depends(get_db),
    admin_user: models.Usuario = Depends(security.require_admin)
):
    """Actualizar nombre, usuario o contraseña del administrador autenticado mediante UPDATE."""
    # 1. Verificar contraseña actual obligatoria
    if not security.verify_password(datos.password_actual, admin_user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="La contraseña actual ingresada es incorrecta."
        )

    # 2. Actualizar nombre completo si viene informado
    if datos.nombre_completo and datos.nombre_completo.strip():
        admin_user.nombre_completo = datos.nombre_completo.strip()

    # 3. Actualizar nombre de usuario si se modificó
    if datos.nuevo_username and datos.nuevo_username.strip() != admin_user.telefono:
        new_user = datos.nuevo_username.strip()
        exists = db.query(models.Usuario).filter(
            models.Usuario.telefono == new_user,
            models.Usuario.id != admin_user.id
        ).first()
        if exists:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="El nombre de usuario ya está registrado por otra cuenta."
            )
        admin_user.telefono = new_user

    # 4. Actualizar contraseña si se especificó una nueva
    if datos.nueva_password and datos.nueva_password.strip():
        new_pwd = datos.nueva_password.strip()
        if len(new_pwd) < 6:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="La nueva contraseña debe tener mínimo 6 caracteres."
            )
        admin_user.password_hash = security.get_password_hash(new_pwd)

    db.commit()
    db.refresh(admin_user)

    # Generar nuevo token con el usuario actualizado
    nuevo_token = security.create_access_token(data={"sub": admin_user.telefono, "role": admin_user.rol})

    return {
        "message": "Perfil de administrador actualizado exitosamente.",
        "user": {
            "id": admin_user.id,
            "nombre_completo": admin_user.nombre_completo,
            "username": admin_user.telefono,
            "rol": admin_user.rol
        },
        "token": nuevo_token
    }


# ────────────────────────────────────────────────────
# PURGA SEGURA DE DATOS DE PRUEBA
# ────────────────────────────────────────────────────

@router.post("/limpiar-datos-prueba")
def purge_test_data(
    db: Session = Depends(get_db),
    admin_user: models.Usuario = Depends(security.require_admin)
):
    """Eliminar todos los clientes y suscripciones de prueba, preservando únicamente los 2 administradores oficiales."""
    from app.routers.autenticacion import ensure_admin_exists
    ensure_admin_exists(db)

    clientes = db.query(models.Usuario).filter(models.Usuario.rol != "admin").all()
    client_ids = [c.id for c in clientes]
    client_phones = [c.telefono for c in clientes]

    u_count = 0
    if client_ids:
        db.query(models.Suscripcion).filter(models.Suscripcion.usuario_id.in_(client_ids)).delete(synchronize_session=False)
        db.query(models.SesionDispositivo).filter(models.SesionDispositivo.usuario_id.in_(client_ids)).delete(synchronize_session=False)
        db.query(models.AccesoMiniposApi).filter(models.AccesoMiniposApi.telefono.in_(client_phones)).delete(synchronize_session=False)
        u_count = db.query(models.Usuario).filter(models.Usuario.rol != "admin").delete(synchronize_session=False)

    db.commit()

    admins_count = db.query(models.Usuario).filter(models.Usuario.rol == "admin").count()
    return {
        "message": f"Purga completada exitosamente. Se eliminaron {u_count} cuentas de prueba. Las {admins_count} cuentas de administradores se preservan intactas.",
        "eliminados": u_count,
        "admins_activos": admins_count
    }

