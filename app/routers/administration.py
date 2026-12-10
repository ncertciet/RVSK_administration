
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from typing import List, Dict, Any

from app.auth.dependencies import verify_jwt
from app.services.validation_service import ValidationService
from app.services.ingestion_service import (
    IngestionService,
    CABOwnershipError
)
from app.config.settings import get_settings
from app.utils.logger import logger


settings = get_settings()


router = APIRouter(
    prefix="/api/v1",
    tags=["Administration Ingestion"]
)


ingestion_service = IngestionService()


# ==========================================================
# CAB ORGANIZATION MAPPING
# ==========================================================

CAB_MAPPING = {
    51: "KVS",
    52: "NVS",
    53: "CBSE",
    54: "OTHER_AUTONOMOUS"
}


@router.post("/ingest")
def ingest_school_data(
    records: List[Dict[str, Any]],
    user=Depends(verify_jwt)
):
    """
    Administration School Master Generic Ingestion API

    Supports:
        1. State / UT submissions
        2. Autonomous Body / CAB submissions

    State / UT:
        - Exactly one state_id per request.
        - Authenticated state_id must match payload state_id.
        - cab_type is set to STATE/UT.

    CAB:
        - Multiple geographical state_ids allowed.
        - No comparison between authenticated organization ID
          and payload geographical state_id.
        - cab_type is derived from authenticated organization ID.
        - Existing UDISE ownership is enforced during ingestion.
    """

    # ==========================================================
    # EMPTY PAYLOAD
    # ==========================================================

    if not records:
        raise HTTPException(
            status_code=400,
            detail={
                "status": "failed",
                "message": "Payload cannot be empty."
            }
        )

    # ==========================================================
    # MAX PAYLOAD SIZE
    # ==========================================================

    if len(records) > settings.MAX_RECORDS_PER_REQUEST:
        raise HTTPException(
            status_code=400,
            detail={
                "status": "failed",
                "message": (
                    f"Maximum "
                    f"{settings.MAX_RECORDS_PER_REQUEST} "
                    f"records allowed."
                )
            }
        )

    # ==========================================================
    # VALIDATE PAYLOAD
    # ==========================================================

    try:
        valid_records, failed_records = (
            ValidationService.validate_payload(records)
        )

    except Exception:

        logger.exception("Validation service failed")

        raise HTTPException(
            status_code=500,
            detail={
                "status": "failed",
                "message": "Validation service failed.",
                "records_received": len(records),
                "records_ingested": 0
            }
        )

    # ==========================================================
    # ORGANIZATION IDENTIFICATION
    # ==========================================================

    try:
        authenticated_id = int(user["state_id"])

    except (KeyError, TypeError, ValueError):

        raise HTTPException(
            status_code=403,
            detail={
                "status": "failed",
                "message": "Invalid authenticated organization ID."
            }
        )

    # ==========================================================
    # IDENTIFY CAB TYPE
    # ==========================================================

    cab_type = CAB_MAPPING.get(authenticated_id)

    is_cab = cab_type is not None

    # State/UT organizations are not present in CAB_MAPPING.
    # Explicitly classify them instead of passing NULL.
    if not is_cab:
        cab_type = "STATE/UT"

    # ==========================================================
    # STATE / UT VALIDATION
    # Existing state validation remains unchanged.
    # ==========================================================

    if not is_cab:

        payload_states = set()

        for record in records:

            school_profile = record.get(
                "school_profile",
                {}
            )

            if isinstance(school_profile, dict):

                state_id = school_profile.get("state_id")

                if state_id is not None:
                    payload_states.add(str(state_id))

        # ======================================================
        # MULTIPLE STATE VALIDATION
        # ======================================================

        if len(payload_states) != 1:

            raise HTTPException(
                status_code=400,
                detail={
                    "status": "failed",
                    "message": (
                        "Payload must contain "
                        "exactly one state_id."
                    ),
                    "payload_states": sorted(payload_states)
                }
            )

        payload_state = next(iter(payload_states))

        # ======================================================
        # TOKEN STATE VALIDATION
        # ======================================================

        authenticated_state = str(authenticated_id)

        if authenticated_state != payload_state:

            raise HTTPException(
                status_code=403,
                detail={
                    "status": "failed",
                    "message": (
                        "Authenticated state does not "
                        "match payload state."
                    ),
                    "authenticated_state": user["state_id"],
                    "payload_state": payload_state
                }
            )

    # ==========================================================
    # CAB VALIDATION
    # ==========================================================

    else:

        logger.info(
            "CAB authenticated: organization_id=%s cab_type=%s",
            authenticated_id,
            cab_type
        )

        # CABs can submit schools belonging to multiple states.
        # Authenticated organization ID is not compared with
        # geographical payload state_id.

    # ==========================================================
    # INJECT AUTHENTICATED CAB TYPE
    # ==========================================================

    for record in valid_records:

        school_profile = record.get("school_profile")

        if not isinstance(school_profile, dict):

            raise HTTPException(
                status_code=422,
                detail={
                    "status": "failed",
                    "message": (
                        "school_profile must be a JSON object."
                    )
                }
            )

        # Never trust client-provided cab_type.
        # CAB submissions receive their authenticated CAB type.
        # State/UT submissions receive STATE/UT.
        school_profile["cab_type"] = cab_type

    # ==========================================================
    # NO VALID RECORDS
    # ==========================================================

    if not valid_records:

        return JSONResponse(
            status_code=422,
            content={
                "status": "validation_failed",
                "message": (
                    "All records failed validation. "
                    "No data was inserted."
                ),
                "records_received": len(records),
                "records_valid": 0,
                "records_failed": len(failed_records),
                "records_ingested": 0,
                "authenticated_user": {
                    "username": user["username"],
                    "state_id": user["state_id"]
                },
                "tables_updated": {},
                "failed_records": failed_records
            }
        )

    # ==========================================================
    # DATABASE INGESTION
    # ==========================================================

    try:

        summary = ingestion_service.ingest(
            valid_records,
            enforce_cab_ownership=is_cab
        )

        # ======================================================
        # FINAL RESPONSE
        # ======================================================

        if failed_records:

            status = "completed_with_errors"

            message = (
                "Valid records were ingested successfully. "
                "Some records failed validation."
            )

        else:

            status = "success"

            message = (
                "Administration data ingested "
                "successfully."
            )

        # ======================================================
        # RESPONSE BODY
        # ======================================================

        response_body = {
            "status": status,
            "message": message,

            "authenticated_user": {
                "username": user["username"],
                "state_id": user["state_id"]
            },

            "records_received": len(records),
            "records_valid": len(valid_records),
            "records_failed": len(failed_records),
            "records_ingested": len(valid_records),

            "tables_updated": summary,
            "failed_records": failed_records
        }

        # ======================================================
        # PARTIAL SUCCESS
        # ======================================================

        if failed_records:

            return JSONResponse(
                status_code=207,
                content=response_body
            )

        # ======================================================
        # COMPLETE SUCCESS
        # ======================================================

        return JSONResponse(
            status_code=200,
            content=response_body
        )

    # ==========================================================
    # CAB / STATE OWNERSHIP CONFLICT
    # HTTP 409 - CONFLICT
    # ==========================================================

    except CABOwnershipError as ex:

        logger.warning(
            "Ownership conflict: udise_code=%s owner=%s "
            "authenticated_organization_id=%s cab_type=%s",
            ex.udise_code,
            ex.owner,
            authenticated_id,
            cab_type
        )

        raise HTTPException(
            status_code=409,
            detail={
                "status": "ownership_conflict",
                "message": str(ex),
                "udise_code": ex.udise_code,
                "owner": ex.owner,
                "authenticated_user": {
                    "username": user["username"],
                    "state_id": user["state_id"]
                },
                "records_received": len(records),
                "records_valid": len(valid_records),
                "records_failed": len(failed_records),
                "records_ingested": 0
            }
        )

    # ==========================================================
    # GENERIC INGESTION FAILURE
    # ==========================================================

    except Exception:

        logger.exception(
            "Administration data ingestion failed"
        )

        raise HTTPException(
            status_code=500,
            detail={
                "status": "failed",
                "message": (
                    "Internal ingestion failure. "
                    "The ingestion operation did not complete "
                    "successfully."
                ),
                "records_received": len(records),
                "records_valid": len(valid_records),
                "records_failed": len(failed_records),
                "records_ingested": 0,
                "error": "Please contact support."
            }
        )


# ==============================================================
# HEALTH
# ==============================================================

@router.get("/health")
def health():

    return {
        "status": "healthy",
        "service": "Administration Ingestion API"
    }
