"""Comprehensive unit tests for shared TryPallet GraphQL field mapping and TMS payloads."""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone

import pytest

from app.carriers.trypallet.mapper import (
    DEFAULT_DETAILED_STATUS_MAP,
    DEFAULT_ORDER_STATUS_MAP,
    build_trypallet_activity,
    extract_trypallet_summary,
    normalize_reference,
    parse_trypallet_order,
    select_matching_order,
)
from app.models import CarrierConfig, ShipmentRef, TrackingJob
from app.tms.payload import ActivityContext, CarrierActivityPayload

REQUIRED_TMS_KEYS = {
    "housebill",
    "proNumber",
    "carrierCode",
    "serviceLevel",
    "billTo",
    "mlStatus",
    "mlLog",
    "mlStartDateTime",
    "mlEndDateTime",
    "mlProcessTime",
    "mlError",
    "reference",
    "pieces",
    "podName",
    "podDateTime",
    "events",
}

ISO_UTC_RX = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
START = datetime(2026, 12, 1, 11, 20, 0, tzinfo=timezone.utc)
END = datetime(2026, 12, 1, 11, 20, 4, tzinfo=timezone.utc)

ALL_8_ORDER_STATUSES = {
    "CANCELLED",
    "CREATED",
    "DELIVERED",
    "FINALIZED",
    "HAS_ISSUE",
    "INVOICED",
    "IN_PROGRESS",
    "ON_HOLD",
}

ALL_36_DETAILED_STATUSES = {
    "ARRIVED",
    "ATTEMPTED",
    "BILLING_ISSUES",
    "CANCELLED",
    "CHARGES_FINALIZED",
    "COMPLETE",
    "CREATED",
    "CREATING",
    "DELIVERED",
    "DELIVERY_SCHEDULED",
    "INVOICE_POSTED",
    "IN_PROGRESS",
    "IN_TRANSIT",
    "LOADED",
    "ON_HAND",
    "ON_HOLD",
    "ON_INVOICE",
    "OSD",
    "OUT_FOR_DELIVERY",
    "OUT_FOR_PICKUP",
    "OUT_FOR_RECOVERY",
    "OUT_FOR_TRANSFER",
    "PARTIALLY_DELIVERED",
    "PARTIALLY_IN_TRANSIT",
    "PARTIALLY_LOADED",
    "PARTIALLY_ON_HAND",
    "PARTIALLY_OUT_FOR_DELIVERY",
    "PARTIALLY_PICKED",
    "PARTIALLY_PLANNED",
    "PICKED",
    "PICKUP_SCHEDULED",
    "PLANNED",
    "RECEIVED",
    "RECEIVED_AT_ORIGIN",
    "RECOVERY_SCHEDULED",
    "TRANSFER_SCHEDULED",
}

CANONICAL_STATUSES = {
    "BOOKED",
    "PICKED_UP",
    "IN_TRANSIT",
    "OUT_FOR_DELIVERY",
    "DELIVERED",
    "EXCEPTION",
}


def _make_job(carrier_code: str, pro: str, housebill: str = "23707228", bill_to: int = 134034) -> TrackingJob:
    cfg = CarrierConfig(
        id=10,
        carrierName=carrier_code,
        carrierCode=carrier_code,
        trackingUrl="https://app.trypallet.com/customer-portal/orders/all",
        billTo=bill_to,
        customerName="Pegasus",
        isActive=True,
    )
    return TrackingJob(
        carrier=cfg,
        shipment=ShipmentRef(housebill=housebill, proNumber=pro, vendorId=carrier_code),
        search_by="proNumber",
        search_value=pro,
    )


# ---------------------------------------------------------------------------
# Redacted real snapshots derived from Phase 2 captures across all 4 carriers
# ---------------------------------------------------------------------------

SPEC_ACTIVE_ORDER = {
    "uuid": "be5b7c61-0c0c-42c1-86ef-38f2ae0ec1ec",
    "name": "1561850",
    "detailedStatusV2": "CREATED",
    "status": "CREATED",
    "receivedDate": None,
    "osd": None,
    "notes": "",
    "externalNotes": None,
    "company": {
        "uuid": "6ddf831b-bae2-48b3-b278-211f5fd17a18",
        "name": "SPECIAL SERVICE FREIGHT CO. OF THE CAROLINAS, INC",
        "timeZone": "America/New_York",
        "standardCarrierAlphaCode": "SSFH",
    },
    "standardOrderFields": {
        "shipperBillOfLadingNumber": "139107381",
        "masterAirwayBillOfLadingNumber": "",
    },
    "shipments": [
        {
            "uuid": "e529ab68-99e6-4905-b74b-5f80e5c85b36",
            "shipmentType": "REGULAR",
            "standardShipmentFields": {
                "pickupOrDelivery": "RECOVERY",
                "deliveryDate": None,
                "deadlineDate": None,
                "service": {"name": "linehaul_delivery"},
            },
            "legs": [
                {
                    "uuid": "b5449894-36d3-43e2-a843-c2e5cb3c67e2",
                    "status": "CREATED",
                    "endStop": {
                        "stopType": "RECOVERY",
                        "status": "NOT_ARRIVED",
                        "timeZone": "America/New_York",
                        "completedAt": None,
                        "proofOfDeliverySignee": None,
                        "address": {
                            "name": "FORWARD AIR - GSP",
                            "line1": "2980 GREEN ROAD",
                            "city": "GREER",
                            "state": "SC",
                            "zip": "29651",
                            "latitude": 34.902805,
                            "longitude": -82.162659,
                        },
                    },
                }
            ],
        },
        {
            "uuid": "5c63fb9a-3747-4996-9b56-4718e0c7bad3",
            "shipmentType": "REGULAR",
            "standardShipmentFields": {
                "pickupOrDelivery": "DELIVERY",
                "deliveryDate": None,
                "deadlineDate": None,
                "service": {"name": "linehaul_delivery"},
            },
            "legs": [
                {
                    "uuid": "1749f3e9-23eb-4c44-9548-082ade1c352b",
                    "status": "CREATED",
                    "endStop": {
                        "stopType": "DELIVERY",
                        "status": "NOT_ARRIVED",
                        "timeZone": "America/New_York",
                        "completedAt": None,
                        "proofOfDeliverySignee": None,
                        "address": {
                            "name": "PIZZA PLACE OF HIGHLAND",
                            "line1": "165 MAIN ST",
                            "city": "HIGHLAND",
                            "state": "NC",
                            "zip": "28741",
                            "latitude": 35.054198,
                            "longitude": -83.201456,
                        },
                    },
                }
            ],
        },
        {
            "uuid": "a1032fc9-89c8-40ea-b3d3-98e260b705a6",
            "shipmentType": "LINE_HAUL",
            "standardShipmentFields": {"pickupOrDelivery": "DELIVERY", "service": None},
            "legs": [],
            "consigneeAddress": None,
        },
        {
            "uuid": "order-charges-dummy",
            "shipmentType": "ORDER_CHARGES",
            "standardShipmentFields": {"pickupOrDelivery": "DELIVERY"},
            "legs": [
                {
                    "status": "COMPLETED",
                    "endStop": {
                        "stopType": "DELIVERY",
                        "status": "COMPLETED",
                        "completedAt": "2026-11-30T10:00:00.000Z",
                        "address": {"city": "WRONG", "state": "XX"},
                    },
                }
            ],
        },
    ],
    "packages": [{"quantity": 1, "weight": 240, "type": "PIECE"}],
}

SPEC_DELIVERED_RICH_ORDER = {
    "uuid": "cb52cf27-2999-4aa7-80fb-f1c0036e883f",
    "name": "1559870",
    "createdAt": "2026-11-25T22:49:32.943Z",
    "updatedAt": "2026-11-30T19:46:12.366Z",
    "status": "FINALIZED",
    "detailedStatus": "Charges Finalized",
    "detailedStatusV2": "CHARGES_FINALIZED",
    "receivedDate": None,
    "pickedDate": None,
    "dateMarkedOnHand": None,
    "isOnHand": False,
    "onHold": False,
    "osd": None,
    "hasDamage": False,
    "hasShortage": False,
    "hasDriverPod": False,
    "refNumbers": ["REF 0189933516"],
    "secondaryRefNumber": "REF 0189933516",
    "tertiaryRefNumber": "SHP FXM0483840",
    "pieceCount": None,
    "pieceCountFromPackages": 1,
    "weight": 256,
    "service": {"uuid": "65542695-c7c5-422e-85e3-8bff4bf3e2c5", "name": "delivery"},
    "vehicleType": None,
    "company": {
        "uuid": "6ddf831b-bae2-48b3-b278-211f5fd17a18",
        "name": "SPECIAL SERVICE FREIGHT CO. OF THE CAROLINAS, INC",
        "timeZone": "America/New_York",
        "standardCarrierAlphaCode": "SSFH",
    },
    "contact": {
        "uuid": "00c604a2-4a6c-4603-a7bd-12487f5e3810",
        "displayName": "PEGASUS LOGISTICS GROUP",
    },
    "standardOrderFields": {
        "hawb": "3049401",
        "shipperBillOfLadingNumber": "3049401",
        "masterAirwayBillOfLadingNumber": "97907371",
        "purchaseOrderNumber": "4502264520",
    },
    "shipments": [
        {
            "uuid": "a79b3bd8-4847-4a47-9985-538a058f214a",
            "status": "FINALIZED",
            "shipmentType": "REGULAR",
            "dateMarkedOfd": None,
            "dateMarkedFinalized": "2026-11-30T19:45:56.437Z",
            "hasSignedPOD": True,
            "shipperAddress": None,
            "consigneeAddress": {
                "name": "WESTINGHOUSE ELECTRIC COMPANY",
                "city": "HOPKINS",
                "state": "SC",
                "latitude": 33.88198,
                "longitude": -80.91771,
            },
            "standardShipmentFields": {
                "pickupOrDelivery": "DELIVERY",
                "deadlineDate": "2026-11-30T17:00:00.000Z",
                "deliveryDate": "2026-11-30T20:00:00.000Z",
                "weight": 256,
                "service": {"name": "delivery"},
            },
            "legs": [
                {
                    "uuid": "ddc00210-90f9-4434-b028-e68bd740f973",
                    "status": "CREATED",  # TryPallet quirk: leg stays CREATED when stop is COMPLETED!
                    "completedAt": "2026-11-30T19:15:00.000Z",
                    "drivers": [],
                    "endStop": {
                        "uuid": "34ae2491-16aa-4668-b8d4-3a24449048d8",
                        "stopType": "DELIVERY",
                        "status": "COMPLETED",
                        "arrivedAt": None,
                        "completedAt": "2026-11-30T19:15:00.000Z",
                        "driverCompletedAt": "2026-11-30T19:15:00.000Z",
                        "proofOfDeliverySignee": "Kenneth Spry",
                        "timeZone": "America/New_York",
                        "localTimeZone": "America/New_York",
                        "equipment": None,
                        "address": {
                            "name": "WESTINGHOUSE ELECTRIC COMPANY",
                            "line1": "5801 BLUFF RD JOSEPH WALDROP PO",
                            "city": "HOPKINS",
                            "state": "SC",
                            "zip": "29061-9121",
                            "latitude": 33.88198,
                            "longitude": -80.91771,
                            "timeZone": "America/New_York",
                        },
                        "routeSlot": None,
                    },
                }
            ],
        }
    ],
    "packages": [
        {
            "quantity": 1,
            "weight": 256,
            "type": "SKID",
            "pieces": [{"status": "DELIVERED", "deliveredAt": "2026-11-30T19:15:00.000Z"}],
        }
    ],
    "orderEvents": [
        {
            "uuid": "ev-1",
            "createdAt": "2026-11-25T22:49:47.538Z",
            "eventType": "ORDER_CREATED",
            "message": "",
            "sourceType": "SYSTEM",
            "targetType": "ORDER",
        },
        {
            "uuid": "ev-2",
            "createdAt": "2026-11-27T16:35:52.370Z",
            "eventType": "ORDER_UPDATED",
            "message": "",
        },
        {
            "uuid": "ev-3",
            "createdAt": "2026-11-27T16:35:54.382Z",
            "eventType": "ORDER_SNAPSHOT",
            "message": "",
        },
        {
            "uuid": "ev-4",
            "createdAt": "2026-11-27T16:35:54.783Z",
            "eventType": "DOCUMENT_SCANNING_ORDER_APPROVED",
            "message": "",
        },
        {
            "uuid": "ev-5",
            "createdAt": "2026-11-30T19:44:53.191Z",
            "eventType": "STOP_PROOF_OF_DELIVERY_SIGNEE_CHANGED",
            "message": 'Proof of delivery signee changed from (none) to "Kenneth Spry"',
        },
        {
            "uuid": "ev-6",
            "createdAt": "2026-11-30T19:44:53.241Z",
            "eventType": "STOP_COMPLETED",
            "message": "",
        },
        {
            "uuid": "ev-7",
            "createdAt": "2026-11-30T19:44:53.342Z",
            "eventType": "STOP_COMPLETED_NOTIFICATION_EMAIL",
            "message": "",
        },
    ],
}

AIRP_DELIVERED_RICH_ORDER = {
    "uuid": "5adfd3e3-173e-48cd-8187-a6a094420725",
    "name": "000123450",
    "createdAt": "2026-11-25T16:58:57.637Z",
    "updatedAt": "2026-11-30T22:34:16.531Z",
    "status": "FINALIZED",
    "detailedStatus": "Charges Finalized",
    "detailedStatusV2": "CHARGES_FINALIZED",
    "receivedDate": "2026-11-25T19:21:20.131Z",
    "dateMarkedOnHand": "2026-11-25T19:21:20.131Z",
    "pieceCount": 1,
    "pieceCountFromPackages": 1,
    "weight": 745,
    "refNumbers": ["DFW 139111821 - DELIVERY"],
    "secondaryRefNumber": "DFW 139111821 - DELIVERY",
    "company": {
        "uuid": "62467149-6c94-422f-9a14-f92540081b21",
        "name": "Airport Drayage",
        "timeZone": "America/Los_Angeles",
        "standardCarrierAlphaCode": "ATJD",
    },
    "contact": {
        "uuid": "b3f86037-4f6a-4eb0-8bb3-46ee0ec3e684",
        "displayName": "PEGASUS",
    },
    "standardOrderFields": {
        "hawb": "DFW 801094064",
        "shipperBillOfLadingNumber": "DFW 801094064",
        "masterAirwayBillOfLadingNumber": "PRO 921753",
        "purchaseOrderNumber": None,
    },
    "shipments": [
        {
            "uuid": "3f8afd05-abef-4aa0-894a-da223b084d1a",
            "status": "FINALIZED",
            "shipmentType": "REGULAR",
            "dateMarkedOfd": "2026-11-26T01:05:23.921Z",
            "dateMarkedFinalized": "2026-11-30T22:34:04.955Z",
            "hasSignedPOD": True,
            "standardShipmentFields": {
                "pickupOrDelivery": "TRANSFER",
                "deadlineDate": "2026-12-03T20:00:00.000Z",
                "deliveryDate": None,
                "service": {"name": "regular"},
            },
            "legs": [
                {
                    "uuid": "82853516-e2b3-4b07-bd29-83c840411527",
                    "status": "CREATED",
                    "drivers": [],
                    "endStop": {
                        "stopType": "TRANSFER",
                        "status": "COMPLETED",
                        "arrivedAt": "2026-11-26T01:05:26.138Z",
                        "completedAt": "2026-11-26T01:05:28.148Z",
                        "driverCompletedAt": "2026-11-26T01:05:28.148Z",
                        "proofOfDeliverySignee": None,
                        "timeZone": "America/Los_Angeles",
                        "equipment": None,
                        "address": {
                            "name": "ACT2",
                            "line1": "5545 NE 148TH AVE",
                            "city": "PORTLAND",
                            "state": "OR",
                            "zip": "97230",
                            "latitude": 45.563203,
                            "longitude": -122.514231,
                            "timeZone": "America/Los_Angeles",
                        },
                        "routeSlot": {
                            "ordinal": 1,
                            "route": {
                                "uuid": "34b783e6-f2f6-4e29-898e-2844d191293a",
                                "driver": {
                                    "uuid": "9d5e80d7-93f4-49e2-b914-fc9905b4bfb5",
                                    "displayName": None,
                                },
                                "equipments": [],
                            },
                        },
                    },
                }
            ],
        }
    ],
    "packages": [{"quantity": 1, "weight": 745, "type": "SKID"}],
}

EAST_ACTIVE_BLANK_TRANSFER_ORDER = {
    "uuid": "d23f0d3f-b73c-4806-bf39-bd40e933192c",
    "name": "309814",
    "status": "CREATED",
    "detailedStatusV2": "PICKUP_SCHEDULED",
    "company": {
        "uuid": "c0c95c2a-42f2-4374-a3f4-1f4435d21a6e",
        "name": "East Coast Logistics",
        "timeZone": "America/New_York",
        "standardCarrierAlphaCode": "ECGC",
    },
    "standardOrderFields": {
        "shipperBillOfLadingNumber": "23707161",
        "masterAirwayBillOfLadingNumber": "",
    },
    "shipments": [
        {
            "uuid": "6e8cec23-df7a-403b-8fcb-11c91656ffb7",
            "shipmentType": "REGULAR",
            "standardShipmentFields": {
                "pickupOrDelivery": "PICKUP",
                "deadlineDate": "2026-12-08T17:00:00.000Z",
                "deliveryDate": None,
                "service": {"name": "pickup"},
            },
            "consigneeAddress": {
                "name": "VISION POINT",
                "city": "NEWINGTON",
                "state": "CT",
            },
            "legs": [
                {
                    "status": "CREATED",
                    "endStop": {
                        "stopType": "PICKUP",
                        "status": "NOT_ARRIVED",
                        "appointmentTime": "2026-12-01T14:00:00.000Z",
                        "completedAt": None,
                        "timeZone": "America/New_York",
                        "address": {
                            "name": "VISION POINT",
                            "line1": "152 ROCKWELL RD. SUITE C9",
                            "city": "NEWINGTON",
                            "state": "CT",
                            "zip": "06111",
                            "latitude": 41.659981,
                            "longitude": -72.73141,
                        },
                    },
                }
            ],
        },
        {
            "uuid": "95f7f580-cc3e-4005-8550-578b4b0a664d",
            "shipmentType": "REGULAR",
            "standardShipmentFields": {
                "pickupOrDelivery": "TRANSFER",
                "deliveryDate": None,
                "service": {"name": "pickup"},
            },
            "consigneeAddress": {
                "name": "",
                "line1": "",
                "line2": None,
                "city": "",
                "state": "",
                "zip": "",
                "country": "",
                "latitude": None,
                "longitude": None,
            },
            "legs": [
                {
                    "status": "CREATED",
                    "endStop": {
                        "stopType": "TRANSFER",
                        "status": "NOT_ARRIVED",
                        "completedAt": None,
                        "timeZone": "America/New_York",
                        "address": {
                            "name": "",
                            "line1": "",
                            "line2": None,
                            "city": "",
                            "state": "",
                            "zip": "",
                            "country": "",
                            "latitude": None,
                            "longitude": None,
                        },
                    },
                }
            ],
        },
    ],
    "packages": [{"quantity": 1, "weight": 210, "type": "SKID"}],
}

EAST_COMPLETED_DELIVERY_ORDER = {
    "uuid": "a6dd2479-ccdb-4023-989d-85bdf03f2ea7",
    "name": "309319",
    "status": "DELIVERED",
    "detailedStatusV2": "COMPLETE",
    "receivedDate": "2026-11-25T20:00:40.580Z",
    "osd": False,
    "company": {
        "uuid": "c0c95c2a-42f2-4374-a3f4-1f4435d21a6e",
        "name": "East Coast Logistics",
        "timeZone": "America/New_York",
        "standardCarrierAlphaCode": "ECGC",
    },
    "standardOrderFields": {
        "shipperBillOfLadingNumber": "23705774",
        "masterAirwayBillOfLadingNumber": "97895820",
    },
    "shipments": [
        {
            "uuid": "874b885f-8d16-434f-a5dc-a16bb54b5f69",
            "status": "DELIVERED",
            "shipmentType": "REGULAR",
            "standardShipmentFields": {
                "pickupOrDelivery": "DELIVERY",
                "deadlineDate": "2026-12-02T17:00:00.000Z",
                "service": {"name": "delivery"},
            },
            "legs": [
                {
                    "status": "COMPLETED",
                    "endStop": {
                        "stopType": "DELIVERY",
                        "status": "COMPLETED",
                        "completedAt": "2026-11-30T20:11:22.173Z",
                        "proofOfDeliverySignee": "Charlene",
                        "timeZone": "America/New_York",
                        "address": {
                            "name": "FISHER SCIENTIFIC COMPANY",
                            "line1": "325 BOWLES ROAD",
                            "city": "AGAWAM",
                            "state": "MA",
                            "zip": "01001",
                            "latitude": 42.057094,
                            "longitude": -72.661538,
                        },
                    },
                }
            ],
        }
    ],
    "packages": [{"quantity": 1, "weight": 564, "type": "SKID"}],
}

BATO_DELIVERED_RICH_ORDER = {
    "uuid": "6e325da7-cf0d-41a4-b0df-0c3cd53796b6",
    "name": "000448099",
    "createdAt": "2026-11-20T20:17:58.720Z",
    "updatedAt": "2026-11-25T16:19:04.332Z",
    "status": "FINALIZED",
    "detailedStatus": "Invoice Posted",
    "detailedStatusV2": "INVOICE_POSTED",
    "refNumbers": ["905620221"],
    "secondaryRefNumber": "905620221",
    "pieceCountFromPackages": 2,
    "weight": 2229,
    "service": {"name": "commercial_pickup"},
    "company": {
        "uuid": "25727df7-6997-4623-809f-345fb50e337b",
        "name": "Baton Rouge Cargo ",  # real trailing space quirk
        "timeZone": "America/Chicago",
        "standardCarrierAlphaCode": "BRBF",
    },
    "contact": {
        "uuid": "1a5b90c0-0fdb-4947-85b0-90693e2dcaf9",
        "displayName": "PEGASUS",
    },
    "standardOrderFields": {
        "hawb": "2228553",
        "shipperBillOfLadingNumber": "2228553",
        "masterAirwayBillOfLadingNumber": "98169613",
    },
    "shipments": [
        {
            "uuid": "ab7cf843-81bf-4160-851d-9a1ed8444b12",
            "status": "FINALIZED",
            "shipmentType": "REGULAR",
            "dateMarkedOfd": "2026-11-23T15:00:03.616Z",
            "dateMarkedFinalized": "2026-11-25T13:06:14.736Z",
            "standardShipmentFields": {
                "pickupOrDelivery": "PICKUP",
                "deliveryDate": "2026-11-23T20:00:00.000Z",
                "service": {"name": "commercial_pickup"},
            },
            "legs": [
                {
                    "status": "CREATED",
                    "drivers": [],
                    "endStop": {
                        "stopType": "PICKUP",
                        "status": "COMPLETED",
                        "arrivedAt": "2026-11-23T21:28:39.814Z",
                        "completedAt": "2026-11-23T22:45:15.667Z",
                        "driverCompletedAt": "2026-11-23T22:45:15.667Z",
                        "proofOfDeliverySignee": "Steven Gearhart",
                        "timeZone": "America/Chicago",
                        "address": {
                            "name": "COCA COLA BOTTLING CO UNITED",
                            "line1": "9696 PLANK ROAD",
                            "city": "BATON ROUGE",
                            "state": "LA",
                            "zip": "70811",
                            "latitude": 30.536871,
                            "longitude": -91.134601,
                        },
                        "routeSlot": {
                            "ordinal": 12,
                            "route": {
                                "driver": {"uuid": "5dbef803-6b0c-4cee-8e79-804b84fb884f", "displayName": None},
                                "equipments": [],
                            },
                        },
                    },
                }
            ],
        },
        {
            "uuid": "d028751f-cf0d-4995-8f28-34b447c0e82f",
            "status": "FINALIZED",
            "shipmentType": "REGULAR",
            "dateMarkedOfd": None,
            "dateMarkedFinalized": "2026-11-25T13:06:14.736Z",
            "standardShipmentFields": {
                "pickupOrDelivery": "TRANSFER",
                "service": {"name": "commercial_pickup"},
            },
            "legs": [
                {
                    "status": "CREATED",
                    "drivers": [],
                    "endStop": {
                        "stopType": "TRANSFER",
                        "status": "COMPLETED",
                        "completedAt": "2026-11-24T06:00:00.000Z",
                        "driverCompletedAt": "2026-11-24T06:00:00.000Z",
                        "proofOfDeliverySignee": "rel to fa",
                        "timeZone": "America/Chicago",
                        "address": {
                            "name": "BILL MCMILLIN INTERIORS",
                            "line1": "3924 GOVERNMENT STREET",
                            "city": "BATON ROUGE",
                            "state": "LA",
                            "zip": "70806",
                            "latitude": 30.444022,
                            "longitude": -91.149349,
                        },
                    },
                }
            ],
        },
    ],
    "packages": [
        {"quantity": 1, "weight": 1173, "pieces": [{"pickedUpAt": "2026-11-23T22:45:15.667Z"}]},
        {"quantity": 1, "weight": 1056, "pieces": [{"pickedUpAt": "2026-11-23T22:45:15.667Z"}]},
    ],
}

BATO_ACTIVE_PLANNED_DELIVERY_ORDER = {
    "uuid": "ba2b4c5c-e094-49e9-9d19-49615c8f348a",
    "name": "000454466",
    "status": "CREATED",
    "detailedStatusV2": "CREATED",
    "company": {
        "uuid": "25727df7-6997-4623-809f-345fb50e337b",
        "name": "Baton Rouge Cargo ",
        "timeZone": "America/Chicago",
        "standardCarrierAlphaCode": "BRBF",
    },
    "standardOrderFields": {
        "shipperBillOfLadingNumber": "23707164",
        "masterAirwayBillOfLadingNumber": "97993336",
    },
    "shipments": [
        {
            "uuid": "fc54f40a-3000-4f8a-bf13-39fdfded2424",
            "shipmentType": "REGULAR",
            "standardShipmentFields": {
                "pickupOrDelivery": "DELIVERY",
                "deliveryDate": "2026-12-03T20:00:00.000Z",  # Planned date only!
                "service": {"name": "commercial_room_of_choice"},
            },
            "legs": [
                {
                    "status": "CREATED",
                    "endStop": {
                        "stopType": "DELIVERY",
                        "status": "NOT_ARRIVED",
                        "appointmentTime": "2026-12-03T17:30:00.000Z",
                        "endAppointmentTime": "2026-12-03T18:00:00.000Z",
                        "completedAt": None,
                        "proofOfDeliverySignee": None,
                        "timeZone": "America/Chicago",
                        "address": {
                            "name": "BYRD REGIONAL HOSPITAL",
                            "city": "LEESVILLE",
                            "state": "LA",
                            "latitude": 31.138516,
                            "longitude": -93.268942,
                        },
                    },
                }
            ],
        }
    ],
    "packages": [{"quantity": 1, "weight": 298}],
}


# ---------------------------------------------------------------------------
# 1. Status Maps (all 8 OrderStatus + all 36 OrderDetailedStatus)
# ---------------------------------------------------------------------------


def test_order_status_map_covers_all_8_enum_values():
    assert set(DEFAULT_ORDER_STATUS_MAP.keys()) == ALL_8_ORDER_STATUSES
    assert set(DEFAULT_ORDER_STATUS_MAP.values()).issubset(CANONICAL_STATUSES)
    assert DEFAULT_ORDER_STATUS_MAP["DELIVERED"] == "DELIVERED"
    assert DEFAULT_ORDER_STATUS_MAP["FINALIZED"] == "DELIVERED"
    assert DEFAULT_ORDER_STATUS_MAP["INVOICED"] == "DELIVERED"
    assert DEFAULT_ORDER_STATUS_MAP["CREATED"] == "BOOKED"
    assert DEFAULT_ORDER_STATUS_MAP["IN_PROGRESS"] == "IN_TRANSIT"
    assert DEFAULT_ORDER_STATUS_MAP["ON_HOLD"] == "EXCEPTION"
    assert DEFAULT_ORDER_STATUS_MAP["HAS_ISSUE"] == "EXCEPTION"
    assert DEFAULT_ORDER_STATUS_MAP["CANCELLED"] == "EXCEPTION"


def test_detailed_status_map_covers_all_36_enum_values():
    assert len(DEFAULT_DETAILED_STATUS_MAP) == 36
    assert set(DEFAULT_DETAILED_STATUS_MAP.keys()) == ALL_36_DETAILED_STATUSES
    assert set(DEFAULT_DETAILED_STATUS_MAP.values()).issubset(CANONICAL_STATUSES)

    for delivered_key in ("DELIVERED", "COMPLETE", "CHARGES_FINALIZED", "ON_INVOICE", "INVOICE_POSTED"):
        assert DEFAULT_DETAILED_STATUS_MAP[delivered_key] == "DELIVERED"

    assert DEFAULT_DETAILED_STATUS_MAP["OUT_FOR_DELIVERY"] == "OUT_FOR_DELIVERY"
    assert DEFAULT_DETAILED_STATUS_MAP["PARTIALLY_OUT_FOR_DELIVERY"] == "OUT_FOR_DELIVERY"
    assert DEFAULT_DETAILED_STATUS_MAP["PARTIALLY_DELIVERED"] == "IN_TRANSIT"
    assert DEFAULT_DETAILED_STATUS_MAP["PICKED"] == "PICKED_UP"
    assert DEFAULT_DETAILED_STATUS_MAP["RECEIVED_AT_ORIGIN"] == "PICKED_UP"
    for exc_key in ("ATTEMPTED", "ON_HOLD", "OSD", "BILLING_ISSUES", "CANCELLED"):
        assert DEFAULT_DETAILED_STATUS_MAP[exc_key] == "EXCEPTION"


def test_cancelled_order_never_marked_delivered():
    cancelled = {
        "uuid": "cancel-1",
        "status": "CANCELLED",
        "detailedStatusV2": "CANCELLED",
        "cancelled": "2026-11-29T12:00:00.000Z",
        "standardOrderFields": {"shipperBillOfLadingNumber": "DFW 9990001"},
        "shipments": [],
    }
    res = parse_trypallet_order(cancelled, reference="9990001", carrier_code="AIRP")
    assert res.status == "EXCEPTION"
    assert res.delivered is False
    assert any(ev.code == "CANCELLED" for ev in res.events)


# ---------------------------------------------------------------------------
# 2. Reference Normalization & Order Matching Across All 4 Carriers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "strip_prefix", "expected"),
    [
        ("DFW 23707228", True, "23707228"),
        ("  dfw   139112200a ", True, "139112200A"),
        ("DFW23706511", True, "23706511"),
        ("23707161", True, "23707161"),
        ("000123681", True, "000123681"),
        ("ORD-12345678", True, "12345678"),
        ("DFW 23707228", False, "DFW 23707228"),
        ("  dfw   139112200a ", False, "DFW 139112200A"),
        ("DFW23706511", False, "DFW23706511"),
        ("", True, ""),
        ("   ", True, ""),
        (None, True, ""),
    ],
)
def test_normalize_reference(raw, strip_prefix, expected):
    assert normalize_reference(raw, strip_station_prefix=strip_prefix) == expected


def test_select_matching_order_airp_suffix_tie_break_and_rejection():
    edges = [
        {
            "cursor": "6723717",
            "node": {
                "uuid": "suffixed-uuid",
                "name": "000123683",
                "standardOrderFields": {"shipperBillOfLadingNumber": "DFW 139112200A"},
            },
        },
        {
            "cursor": "6641000",
            "node": {
                "uuid": "unsuffixed-uuid",
                "name": "000122838",
                "standardOrderFields": {"shipperBillOfLadingNumber": "DFW 139112200"},
            },
        },
    ]

    # Must NOT grab edges[0] ("DFW 139112200A") for unsuffixed query "139112200"
    winner = select_matching_order(edges, "139112200")
    assert winner is not None
    assert winner["uuid"] == "unsuffixed-uuid"

    # When ONLY the letter-suffixed order exists, unsuffixed query must return None
    assert select_matching_order([edges[0]], "139112200") is None

    # Explicit suffixed query matches the suffixed order (with or without station prefix)
    assert select_matching_order(edges, "DFW 139112200A")["uuid"] == "suffixed-uuid"
    assert select_matching_order(edges, "139112200A")["uuid"] == "suffixed-uuid"


def test_select_matching_order_bato_east_spec_and_priority_tiers():
    bato_edges = [
        {
            "node": {
                "uuid": "bato-unspaced",
                "name": "000451390",
                "standardOrderFields": {"shipperBillOfLadingNumber": "DFW23706511"},
            }
        }
    ]
    assert select_matching_order(bato_edges, "23706511")["uuid"] == "bato-unspaced"
    assert select_matching_order(bato_edges, "23706511", strip_station_prefix=False) is None

    # Strict tier ranking: exact HAWB (1) > normalized HAWB (2) > MAWB/name (3) > PO/ref (5/6)
    mixed_edges = [
        {
            "node": {
                "uuid": "ref-match",
                "name": "999999",
                "secondaryRefNumber": "REF 23707161",
                "standardOrderFields": {"shipperBillOfLadingNumber": "OTHER-1"},
            }
        },
        {
            "node": {
                "uuid": "mawb-match",
                "name": "888888",
                "standardOrderFields": {
                    "shipperBillOfLadingNumber": "OTHER-2",
                    "masterAirwayBillOfLadingNumber": "23707161",
                },
            }
        },
        {
            "node": {
                "uuid": "norm-hawb-match",
                "name": "777777",
                "standardOrderFields": {"shipperBillOfLadingNumber": "DFW 23707161"},
            }
        },
        {
            "node": {
                "uuid": "exact-hawb-match",
                "name": "309814",
                "standardOrderFields": {"shipperBillOfLadingNumber": "23707161"},
            }
        },
    ]
    assert select_matching_order(mixed_edges, "23707161")["uuid"] == "exact-hawb-match"
    assert select_matching_order(mixed_edges[:3], "23707161")["uuid"] == "norm-hawb-match"
    assert select_matching_order(mixed_edges[:2], "23707161")["uuid"] == "mawb-match"
    assert select_matching_order(mixed_edges[:1], "23707161")["uuid"] == "ref-match"

    # Accepts raw node dicts directly (defensive) and matches order name / PO / MAWB
    raw_nodes = [SPEC_DELIVERED_RICH_ORDER]
    assert select_matching_order(raw_nodes, "1559870")["uuid"] == SPEC_DELIVERED_RICH_ORDER["uuid"]
    assert select_matching_order(raw_nodes, "97907371")["uuid"] == SPEC_DELIVERED_RICH_ORDER["uuid"]
    assert select_matching_order(raw_nodes, "4502264520")["uuid"] == SPEC_DELIVERED_RICH_ORDER["uuid"]
    assert select_matching_order(raw_nodes, "0189933516")["uuid"] == SPEC_DELIVERED_RICH_ORDER["uuid"]
    assert select_matching_order([], "23707161") is None
    assert select_matching_order(raw_nodes, "   ") is None


# ---------------------------------------------------------------------------
# 3. Carrier Fixture Extraction, Quirks, Events & TMS Payload Compliance
# ---------------------------------------------------------------------------


def test_spec_active_ignores_line_haul_and_order_charges():
    summary = extract_trypallet_summary(SPEC_ACTIVE_ORDER)
    assert summary["shipment_id"] == "be5b7c61-0c0c-42c1-86ef-38f2ae0ec1ec"
    assert summary["hawb"] == "139107381"
    assert summary["mawb"] is None
    assert summary["origin"] == "GREER, SC"
    assert summary["destination"] == "HIGHLAND, NC"
    assert summary["pod_name"] is None
    assert summary["pod_datetime"] is None
    assert summary["delivery_date"] is None
    assert summary["pieces"] == 1
    assert summary["weight"] == 240.0
    assert summary["service_level"] == "linehaul_delivery"
    assert summary["driver"] is None
    assert summary["equipment"] is None

    res = parse_trypallet_order(SPEC_ACTIVE_ORDER, reference="139107381", carrier_code="SPEC", bill_to="134034")
    assert res.status == "BOOKED"
    assert res.delivered is False
    assert res.origin == "GREER, SC"
    assert res.destination == "HIGHLAND, NC"
    assert res.pod_datetime is None

    job = _make_job("SPEC", "139107381", housebill="139107381")
    wire = build_trypallet_activity(job, res, status="ok", ml_start=START, ml_end=END).to_wire_dict()
    assert set(wire.keys()) == REQUIRED_TMS_KEYS
    assert wire["mlStatus"] == 3
    assert wire["podDateTime"] is None
    assert wire["podName"] == ""
    assert wire["pieces"] == 1
    assert wire["serviceLevel"] == "linehaul_delivery"


def test_spec_delivered_rich_leg_created_quirk_events_and_documents():
    docs = [
        {
            "uuid": "doc-1",
            "fileName": "DeliveryAlert.pdf",
            "type": "PROOF_OF_DELIVERY_SCANNED",
            "fileType": "application/pdf",
            "isDeleted": False,
            "preSignedGetUrl": "https://s3.example/secret?X-Amz-Signature=SECRET",
            "createdAt": "2026-11-25T22:49:47.443Z",
        },
        {
            "uuid": "doc-deleted",
            "fileName": "old.pdf",
            "type": "OTHER",
            "isDeleted": True,
        },
    ]
    res = parse_trypallet_order(
        {"data": {"order": SPEC_DELIVERED_RICH_ORDER}},
        reference="3049401",
        carrier_code="SPEC",
        bill_to="134034",
        documents=docs,
    )

    assert res.status == "DELIVERED"
    assert res.delivered is True
    assert res.reference == "3049401"
    assert res.origin is None
    assert res.destination == "HOPKINS, SC"
    assert res.pod_name == "Kenneth Spry"
    assert res.pod_datetime == "2026-11-30T19:15:00Z"
    assert res.delivery_date == "2026-11-30T19:15:00Z"
    assert res.pieces == 1
    assert res.weight == 256.0
    assert res.service_level == "delivery"

    # Full TryPallet summary preserved in raw, without leaking presigned URLs
    assert res.raw["mawb"] == "97907371"
    assert res.raw["po_number"] == "4502264520"
    assert res.raw["customer"] == {
        "name": "PEGASUS LOGISTICS GROUP",
        "uuid": "00c604a2-4a6c-4603-a7bd-12487f5e3810",
    }
    assert res.raw["carrier"]["scac"] == "SSFH"
    assert res.raw["driver"] is None
    assert res.raw["equipment"] is None
    assert len(res.raw["documents"]) == 1
    assert "preSignedGetUrl" not in res.raw["documents"][0]

    # Events filtered, chronologically ordered, deduplicated, code <= 50 chars
    codes = [ev.code for ev in res.events]
    assert "ORDER_SNAPSHOT" not in codes
    assert "STOP_COMPLETED_NOTIFICATION_EMAIL" not in codes
    assert "ORDER_UPDATED" not in codes
    assert codes == [
        "ORDER_CREATED",
        "DOCUMENT_SCANNING_ORDER_APPROVED",
        "DELIVERED",
        "STOP_PROOF_OF_DELIVERY_SIGNEE_CHANGED",
        "STOP_COMPLETED",
        "FINALIZED",
    ]
    timestamps = [ev.timestamp for ev in res.events]
    assert timestamps == sorted(timestamps)
    assert all(ISO_UTC_RX.match(ts) for ts in timestamps)
    assert all(len(ev.code) <= 50 for ev in res.events)

    delivered_ev = next(ev for ev in res.events if ev.code == "DELIVERED")
    assert delivered_ev.city == "HOPKINS"
    assert delivered_ev.state == "SC"
    assert delivered_ev.lat == pytest.approx(33.88198)
    assert delivered_ev.long == pytest.approx(-80.91771)

    job = _make_job("SPEC", "3049401", housebill="3049401")
    wire = build_trypallet_activity(job, res, status="ok", ml_start=START, ml_end=END).to_wire_dict()
    assert set(wire.keys()) == REQUIRED_TMS_KEYS
    assert wire["mlStatus"] == 3
    assert wire["podName"] == "Kenneth Spry"
    assert wire["podDateTime"] == "2026-11-30T19:15:00Z"
    assert wire["mlStartDateTime"] == "2026-12-01T11:20:00Z"
    assert wire["mlEndDateTime"] == "2026-12-01T11:20:04Z"
    assert wire["mlProcessTime"] == 4000
    assert json.dumps(wire)  # valid JSON


def test_airp_delivered_rich_no_invented_driver_and_on_hand_deduped():
    res = parse_trypallet_order(
        AIRP_DELIVERED_RICH_ORDER,
        reference="801094064",
        carrier_code="AIRP",
        bill_to="134034",
        default_timezone="America/Los_Angeles",
    )
    assert res.status == "DELIVERED"
    assert res.delivered is True
    assert res.reference == "DFW 801094064"
    assert res.origin is None
    assert res.destination == "PORTLAND, OR"
    assert res.pod_name is None
    assert res.pod_datetime == "2026-11-26T01:05:28Z"
    assert res.raw["driver"] is None
    assert res.raw["equipment"] is None

    # receivedDate == dateMarkedOnHand must produce a single ON_HAND event
    on_hand_events = [ev for ev in res.events if ev.code == "ON_HAND"]
    assert len(on_hand_events) == 1
    assert [ev.code for ev in res.events] == [
        "ORDER_CREATED",
        "ON_HAND",
        "OUT_FOR_DELIVERY",
        "TRANSFER_ARRIVED",
        "TRANSFER_COMPLETED",
        "FINALIZED",
    ]


def test_east_blank_transfer_address_ignored_and_completed_eta():
    active = parse_trypallet_order(
        EAST_ACTIVE_BLANK_TRANSFER_ORDER,
        reference="23707161",
        carrier_code="EAST",
        bill_to="134034",
    )
    assert active.status == "BOOKED"
    assert active.delivered is False
    assert active.origin == "NEWINGTON, CT"
    assert active.destination is None  # blank TRANSFER address ignored, pickup consigneeAddress ignored
    assert active.delivery_date is None
    assert active.pod_datetime is None

    eta_payload = {
        "874b885f-8d16-434f-a5dc-a16bb54b5f69": {
            "data": {
                "etaForCustomerPortal": {
                    "arrivalTime": "2026-11-30T16:03:12.400Z",
                    "finishTime": "2026-11-30T16:18:12.400Z",
                }
            }
        }
    }
    completed = parse_trypallet_order(
        EAST_COMPLETED_DELIVERY_ORDER,
        reference="23705774",
        carrier_code="EAST",
        bill_to="134034",
        eta_data=eta_payload,
    )
    assert completed.status == "DELIVERED"
    assert completed.delivered is True
    assert completed.origin is None
    assert completed.destination == "AGAWAM, MA"
    assert completed.pod_name == "Charlene"
    assert completed.pod_datetime == "2026-11-30T20:11:22Z"
    assert completed.eta == "2026-11-30T16:03:12Z"


def test_bato_trailing_space_company_and_planned_delivery_not_actual():
    delivered = parse_trypallet_order(
        BATO_DELIVERED_RICH_ORDER,
        reference="2228553",
        carrier_code="BATO",
        bill_to="134034",
        default_timezone="America/Chicago",
    )
    assert delivered.status == "DELIVERED"
    assert delivered.delivered is True
    assert delivered.raw["carrier"]["name"] == "Baton Rouge Cargo"
    assert delivered.origin == "BATON ROUGE, LA"
    assert delivered.destination == "BATON ROUGE, LA"
    assert delivered.pickup_date == "2026-11-23T22:45:15Z"
    assert delivered.delivery_date == "2026-11-24T06:00:00Z"
    assert delivered.pod_name == "rel to fa"
    assert delivered.pod_datetime == "2026-11-24T06:00:00Z"
    assert delivered.pieces == 2
    assert delivered.weight == 2229.0
    assert delivered.raw["driver"] is None
    assert delivered.raw["equipment"] is None

    active = parse_trypallet_order(
        BATO_ACTIVE_PLANNED_DELIVERY_ORDER,
        reference="23707164",
        carrier_code="BATO",
        bill_to="134034",
        default_timezone="America/Chicago",
    )
    assert active.status == "BOOKED"
    assert active.delivered is False
    assert active.delivery_date is None  # planned standardShipmentFields.deliveryDate is NOT actual delivery!
    assert active.pod_datetime is None
    assert active.eta == "2026-12-03T17:30:00Z"

    job = _make_job("BATO", "23707164", housebill="23707164")
    wire = build_trypallet_activity(job, active, status="ok", ml_start=START, ml_end=END).to_wire_dict()
    assert wire["podDateTime"] is None


# ---------------------------------------------------------------------------
# 4. Edge Cases, Missing Fields, Event Code Capping & Both Activity Forms
# ---------------------------------------------------------------------------


def test_empty_and_missing_fields_never_invented():
    res = parse_trypallet_order({}, reference="MISSING123", carrier_code="SPEC", bill_to="134034")
    assert res.reference == "MISSING123"
    assert res.status == "UNKNOWN"
    assert res.delivered is False
    assert res.origin is None
    assert res.destination is None
    assert res.pickup_date is None
    assert res.delivery_date is None
    assert res.eta is None
    assert res.pieces is None
    assert res.weight is None
    assert res.service_level is None
    assert res.pod_name is None
    assert res.pod_datetime is None
    assert res.events == []
    assert res.raw["driver"] is None
    assert res.raw["equipment"] is None
    assert res.raw["customer"] is None
    assert res.raw["carrier"] is None


def test_long_event_code_capped_and_duplicate_events_deduplicated():
    long_code = "VERY_LONG_CUSTOM_TRYPALLET_ORDER_EVENT_TYPE_EXCEEDING_FIFTY_CHARACTERS"
    order = {
        "uuid": "ev-cap-1",
        "status": "IN_PROGRESS",
        "detailedStatusV2": "IN_TRANSIT",
        "standardOrderFields": {"shipperBillOfLadingNumber": "555111"},
        "orderEvents": [
            {"createdAt": "2026-11-29T10:00:00.000Z", "eventType": long_code, "message": "Duplicate scan"},
            {"createdAt": "2026-11-29T10:00:00Z", "eventType": long_code, "message": "Duplicate scan"},
        ],
    }
    res = parse_trypallet_order(order, reference="555111", carrier_code="EAST", bill_to="134034")
    assert len(res.events) == 1
    assert len(res.events[0].code) == 50
    assert res.events[0].lat is None
    assert res.events[0].long is None

    job = _make_job("EAST", "555111", housebill="555111")
    wire = build_trypallet_activity(job, res, status="ok", ml_start=START, ml_end=END).to_wire_dict()
    ev = wire["events"][0]
    assert len(ev["code"]) == 50
    assert ev["lat"] == 0
    assert ev["long"] == 0
    assert "city" not in ev
    assert "state" not in ev
    assert ISO_UTC_RX.match(ev["eventDateTime"])


def test_build_trypallet_activity_supports_both_ctx_and_keyword_forms_and_none_result():
    job = _make_job("AIRP", "23707228", housebill="HB-9001", bill_to=134034)

    # 1. Keyword form with result=None (not_found)
    not_found_model = build_trypallet_activity(
        job,
        None,
        status="not_found",
        ml_start=START,
        ml_end=END,
        error_message="No matching TryPallet order found",
    )
    assert isinstance(not_found_model, CarrierActivityPayload)
    nf_wire = not_found_model.to_wire_dict()
    assert set(nf_wire.keys()) == REQUIRED_TMS_KEYS
    assert nf_wire["housebill"] == "HB-9001"
    assert nf_wire["proNumber"] == "23707228"
    assert nf_wire["carrierCode"] == "AIRP"
    assert nf_wire["billTo"] == 134034
    assert nf_wire["mlStatus"] == 4
    assert nf_wire["mlError"] == "No matching TryPallet order found"
    assert nf_wire["podDateTime"] is None
    assert nf_wire["events"] == []

    # 2. Keyword form with result=None (error)
    err_wire = build_trypallet_activity(
        job,
        None,
        status="error",
        ml_start=START,
        ml_end=END,
        error_message="GraphQL timeout",
    ).to_wire_dict()
    assert set(err_wire.keys()) == REQUIRED_TMS_KEYS
    assert err_wire["mlStatus"] == 4
    assert err_wire["mlError"] == "GraphQL timeout"
    assert err_wire["podDateTime"] is None

    # 3. Standard BaseCarrier positional ActivityContext form
    ctx = ActivityContext(
        outcome="missing",
        ml_start=START,
        ml_end=END,
        ml_status=4,
        ml_log="contract check",
        ml_error="",
    )
    ctx_model = build_trypallet_activity(job, None, ctx)
    assert isinstance(ctx_model, CarrierActivityPayload)
    ctx_wire = ctx_model.to_wire_dict()
    assert set(ctx_wire.keys()) == REQUIRED_TMS_KEYS
    assert ctx_wire["billTo"] == 134034
    assert ctx_wire["housebill"] == "HB-9001"
    assert ctx_wire["carrierCode"] == "AIRP"
    assert ctx_wire["podDateTime"] is None
