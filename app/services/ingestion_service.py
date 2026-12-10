
from typing import Dict, List, Any
from psycopg2 import sql
from psycopg2.extras import execute_values
from app.database.connection import get_connection, release_connection
from app.config.table_schema import TABLES
from app.config.settings import get_settings
from app.services.table_mapper import TableMapper
from app.utils.logger import logger


settings = get_settings()


# ==========================================================
# CAB OWNERSHIP EXCEPTION
# ==========================================================

class CABOwnershipError(Exception):
    """
    Raised when a CAB attempts to update a school
    owned by another organization or State/UT.
    """

    def __init__(self, udise_code, owner):

        self.udise_code = udise_code
        self.owner = owner

        super().__init__(
            f"UDISE code {udise_code} cannot be updated. "
            f"This school is owned by {owner}."
        )


# ==========================================================
# INGESTION SERVICE
# ==========================================================

class IngestionService:
    """
    Generic ingestion engine.

    Flow:

        API Payload
            |
        Validation
            |
        TableMapper
            |
        Bulk UPSERT
            |
        PostgreSQL

    UPSERT business rules:

        Yearly tables:
            same UDISE + same Academic Year -> UPDATE
            same UDISE + different Academic Year -> INSERT

        Master school table:

            State / UT:
                Existing UDISE -> Existing generic UPSERT
                New UDISE      -> INSERT

            CAB:
                New UDISE                  -> INSERT
                Existing UDISE, same CAB   -> UPDATE
                Existing UDISE, other CAB  -> REJECT
                Existing UDISE, NULL CAB   -> REJECT

    CAB ownership is enforced atomically through
    PostgreSQL ON CONFLICT DO UPDATE WHERE.
    """

    def __init__(self):

        self.mapper = TableMapper()

    # ======================================================
    # MAIN INGESTION METHOD
    # ======================================================

    def ingest(
        self,
        records: List[Dict[str, Any]],
        enforce_cab_ownership: bool = False
    ) -> Dict[str, int]:

        """
        Ingest only records that have already passed
        ValidationService.

        enforce_cab_ownership:
            Retained for backward compatibility. Ownership protection
            is always applied to master_schools_location for both
            CAB and State/UT submissions.

        Returns:
            {
                "master_schools_location": number_of_rows,
                "school_enrollment_statistics": number_of_rows,
                ...
            }
        """

        conn = None
        cur = None

        summary: Dict[str, int] = {}

        try:

            conn = get_connection()
            cur = conn.cursor()

            for record_chunk in self._chunks(records):

                # --------------------------------------------------
                # TABLE MAPPER
                # --------------------------------------------------

                mapped = self.mapper.split_records(
                    record_chunk
                )

                # --------------------------------------------------
                # PROCESS EACH TABLE
                # --------------------------------------------------

                for table_name, table_records in mapped.items():

                    if not table_records:
                        continue

                    # --------------------------------------------------
                    # CAB OWNERSHIP PROTECTION
                    # Apply only to master school location.
                    # --------------------------------------------------

                    if table_name == "master_schools_location":

                        self._bulk_upsert_cab_master(
                            cur,
                            table_name,
                            table_records
                        )

                    else:

                        self._bulk_upsert(
                            cur,
                            table_name,
                            table_records
                        )

                    summary[table_name] = (
                        summary.get(table_name, 0)
                        + len(table_records)
                    )

            # --------------------------------------------------
            # COMMIT COMPLETE TRANSACTION
            # --------------------------------------------------

            conn.commit()

            logger.info(
                "Transaction committed successfully. "
                "Records processed: %s",
                len(records)
            )

            return summary

        except Exception as ex:

            # --------------------------------------------------
            # ROLLBACK COMPLETE TRANSACTION
            # --------------------------------------------------

            if conn is not None:
                conn.rollback()

            logger.exception(
                "Ingestion transaction rolled back: %s",
                ex
            )

            raise

        finally:

            if cur is not None:
                cur.close()

            if conn is not None:
                release_connection(conn)

    # ======================================================
    # CHUNK PROCESSING
    # ======================================================

    def _chunks(self, records: List[Dict[str, Any]]):

        """
        Split a large payload into configurable chunks.
        """

        chunk_size = max(
            1,
            settings.CHUNK_SIZE
        )

        for index in range(
            0,
            len(records),
            chunk_size
        ):

            yield records[
                index:index + chunk_size
            ]

    # ======================================================
    # CAB MASTER SCHOOL OWNERSHIP-AWARE UPSERT
    # ======================================================

    def _bulk_upsert_cab_master(
        self,
        cursor,
        table_name: str,
        rows: List[Dict[str, Any]]
    ):

        """
        Ownership-aware UPSERT for master_schools_location.

        Ownership rules:

        1. New UDISE code: INSERT allowed.
        2. Existing CAB-owned UDISE: only the same CAB can UPDATE.
        3. Existing STATE/UT-owned UDISE: only the same State/UT
           (matching state_id) can UPDATE.
        4. Different owner or NULL/unknown owner: REJECT.

        Ownership validation is performed directly inside
        PostgreSQL's ON CONFLICT operation.
        """

        if not rows:
            return

        if table_name != "master_schools_location":

            raise ValueError(
                "CAB ownership UPSERT can only be used "
                "for master_schools_location."
            )

        if table_name not in TABLES:

            raise ValueError(
                f"Table '{table_name}' is not configured in TABLES."
            )

        config = TABLES[table_name]

        columns = [
            column
            for column in config["columns"]
            if column not in (
                "created_date",
                "updated_date"
            )
        ]

        primary_key = config["primary_key"]

        if isinstance(primary_key, str):
            primary_key = [primary_key]

        if not primary_key:

            raise ValueError(
                f"Table '{table_name}' must define a primary key."
            )

        if "cab_type" not in columns:

            raise ValueError(
                "cab_type is missing from master_schools_location "
                "table configuration."
            )

        if "udise_code" not in primary_key:

            raise ValueError(
                "udise_code must be part of the master table primary key."
            )

        # --------------------------------------------------
        # UPDATE COLUMNS
        # --------------------------------------------------

        update_columns = [
            column
            for column in columns
            if column not in primary_key
        ]

        update_parts = [

            sql.SQL("{column} = EXCLUDED.{column}").format(
                column=sql.Identifier(column)
            )

            for column in update_columns
        ]

        update_parts.append(
            sql.SQL("updated_date = CURRENT_TIMESTAMP")
        )

        # --------------------------------------------------
        # OWNERSHIP-AWARE UPSERT
        # --------------------------------------------------

        query = sql.SQL("""
            INSERT INTO {table} AS existing
                ({columns})

            VALUES ({placeholders})

            ON CONFLICT ({primary_key})

            DO UPDATE SET
                {updates}

            WHERE
                existing.cab_type = EXCLUDED.cab_type
                AND (
                    EXCLUDED.cab_type <> 'STATE/UT'
                    OR existing.state_id = EXCLUDED.state_id
                )

            RETURNING existing.udise_code

        """).format(

            table=sql.Identifier(
                "administration",
                table_name
            ),

            columns=sql.SQL(", ").join(
                sql.Identifier(column)
                for column in columns
            ),

            placeholders=sql.SQL(", ").join(
                sql.Placeholder()
                for _ in columns
            ),

            primary_key=sql.SQL(", ").join(
                sql.Identifier(column)
                for column in primary_key
            ),

            updates=sql.SQL(", ").join(
                update_parts
            )
        )

        # --------------------------------------------------
        # OWNER LOOKUP FOR ERROR REPORTING
        # --------------------------------------------------

        owner_query = sql.SQL("""
            SELECT cab_type, state_id

            FROM administration.master_schools_location

            WHERE udise_code = %s

        """)

        valid_owners = {
            "KVS",
            "NVS",
            "CBSE",
            "OTHER_AUTONOMOUS",
            "STATE/UT"
        }

        cab_names = {
            "KVS": "KVS",
            "NVS": "NVS",
            "CBSE": "CBSE",
            "OTHER_AUTONOMOUS": "OTHER_AUTONOMOUS",
            "STATE/UT": "State/UT"
        }

        # --------------------------------------------------
        # PROCESS EACH CAB MASTER RECORD
        # --------------------------------------------------

        for row in rows:

            udise_code = row.get("udise_code")
            cab_type = row.get("cab_type")
            state_id = row.get("state_id")

            # --------------------------------------------------
            # VALIDATE INCOMING OWNER
            # --------------------------------------------------

            if cab_type not in valid_owners:

                raise ValueError(
                    "Invalid ownership information "
                    f"for UDISE code {udise_code}. "
                    "Expected KVS, NVS, CBSE, OTHER_AUTONOMOUS "
                    "or STATE/UT."
                )

            if cab_type == "STATE/UT" and state_id is None:

                raise ValueError(
                    "state_id is required for State/UT ownership "
                    f"for UDISE code {udise_code}."
                )

            # --------------------------------------------------
            # PREPARE VALUES
            # --------------------------------------------------

            values = tuple(
                row.get(column)
                for column in columns
            )

            # --------------------------------------------------
            # EXECUTE OWNERSHIP-AWARE UPSERT
            # --------------------------------------------------

            cursor.execute(
                query,
                values
            )

            result = cursor.fetchone()

            # --------------------------------------------------
            # NO ROW RETURNED
            #
            # This means an existing UDISE code conflicted,
            # but its stored cab_type did not match.
            # --------------------------------------------------

            if result is None:

                cursor.execute(
                    owner_query,
                    (udise_code,)
                )

                existing_record = cursor.fetchone()

                if existing_record:

                    existing_cab_type, existing_state_id = existing_record

                    if existing_cab_type == "STATE/UT":

                        owner = (
                            f"State/UT (state_id={existing_state_id})"
                        )

                    elif existing_cab_type is None:

                        owner = "Unclassified owner (cab_type is NULL)"

                    else:

                        owner = cab_names.get(
                            existing_cab_type,
                            existing_cab_type
                        )

                    if (
                        existing_cab_type == "STATE/UT"
                        and cab_type == "STATE/UT"
                        and existing_state_id != state_id
                    ):
                        owner = (
                            f"State/UT (state_id={existing_state_id}); "
                            f"incoming state_id={state_id}"
                        )

                else:

                    owner = "another organization"

                logger.warning(
                    "Ownership conflict: "
                    "UDISE=%s incoming_owner=%s incoming_state_id=%s "
                    "existing_owner=%s",
                    udise_code,
                    cab_type,
                    state_id,
                    owner
                )

                raise CABOwnershipError(
                    udise_code=udise_code,
                    owner=owner
                )

            # --------------------------------------------------
            # SUCCESS
            # --------------------------------------------------

            logger.info(
                "Master ownership UPSERT successful: "
                "UDISE=%s owner=%s state_id=%s",
                udise_code,
                cab_type,
                state_id
            )

        logger.info(
            "Ownership-aware master UPSERT completed: table=%s rows=%s",
            table_name,
            len(rows)
        )

    # ======================================================
    # GENERIC BULK UPSERT
    # Existing logic preserved for State/UT and yearly tables.
    # ======================================================

    def _bulk_upsert(
        self,
        cursor,
        table_name: str,
        rows: List[Dict[str, Any]]
    ):

        """
        Bulk UPSERT into one administration table.

        Conflict behavior comes directly from
        TABLES[table_name]["primary_key"].

        Master:
            same UDISE -> UPDATE
            new UDISE  -> INSERT

        Yearly tables:
            same UDISE + same academic_year -> UPDATE
            same UDISE + different academic_year -> INSERT
        """

        if not rows:
            return

        if table_name not in TABLES:

            raise ValueError(
                f"Table '{table_name}' is not configured in TABLES."
            )

        config = TABLES[table_name]

        columns = config["columns"]
        pk = config["primary_key"]

        # --------------------------------------------------
        # NORMALIZE PRIMARY KEY
        # --------------------------------------------------

        if isinstance(pk, str):
            pk = [pk]

        if not pk:

            raise ValueError(
                f"Table '{table_name}' must define a primary_key."
            )

        missing_pk_columns = [
            column
            for column in pk
            if column not in columns
        ]

        if missing_pk_columns:

            raise ValueError(
                f"Table '{table_name}' primary key columns "
                f"{missing_pk_columns} are not present in TABLES columns."
            )

        # --------------------------------------------------
        # PREVENT AUDIT COLUMN OVERWRITES
        # --------------------------------------------------

        payload_columns = [

            column
            for column in columns
            if column not in (
                "created_date",
                "updated_date"
            )

        ]

        if not payload_columns:

            raise ValueError(
                f"No payload columns configured for '{table_name}'."
            )

        # --------------------------------------------------
        # UPDATE COLUMNS
        # --------------------------------------------------

        update_columns = [

            column
            for column in payload_columns
            if column not in pk

        ]

        # --------------------------------------------------
        # BUILD UPDATE CLAUSE
        # --------------------------------------------------

        if update_columns:

            update_parts = [

                sql.SQL("{column} = EXCLUDED.{column}").format(
                    column=sql.Identifier(column)
                )

                for column in update_columns

            ]

            update_parts.append(
                sql.SQL("updated_date = CURRENT_TIMESTAMP")
            )

            conflict_action = sql.SQL(
                "DO UPDATE SET {updates}"
            ).format(

                updates=sql.SQL(", ").join(
                    update_parts
                )

            )

        else:

            conflict_action = sql.SQL(
                "DO NOTHING"
            )

        # --------------------------------------------------
        # BUILD INSERT ... ON CONFLICT ... DO UPDATE
        # --------------------------------------------------

        query = sql.SQL("""
            INSERT INTO {table}
                ({columns})

            VALUES %s

            ON CONFLICT ({conflict_columns})

            {conflict_action}

        """).format(

            table=sql.Identifier(
                "administration",
                table_name
            ),

            columns=sql.SQL(", ").join(
                sql.Identifier(column)
                for column in payload_columns
            ),

            conflict_columns=sql.SQL(", ").join(
                sql.Identifier(column)
                for column in pk
            ),

            conflict_action=conflict_action

        )

        # --------------------------------------------------
        # BUILD VALUES
        # --------------------------------------------------

        values = [

            tuple(
                row.get(column)
                for column in payload_columns
            )

            for row in rows

        ]

        # --------------------------------------------------
        # EXECUTE BULK UPSERT
        # --------------------------------------------------

        execute_values(

            cursor,

            query,

            values,

            page_size=max(
                1,
                settings.CHUNK_SIZE
            )

        )

        logger.info(
            "Bulk UPSERT completed: "
            "table=%s rows=%s conflict_key=%s",
            table_name,
            len(rows),
            pk
        )
