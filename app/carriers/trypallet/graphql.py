"""Verified inline GraphQL queries and response helpers for TryPallet."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

TRYPALLET_GRAPHQL_HEADERS: dict[str, str] = {
    "content-type": "application/json",
    "accept": "application/json",
    "origin": "https://app.trypallet.com",
    "referer": "https://app.trypallet.com/",
    "x-graphql-client-name": "tms-frontend",
}

ME_OPERATION_NAME = "MeAsThirdPartyUser"
CUSTOMER_PORTAL_ORDERS_OPERATION_NAME = "CustomerPortalOrders"
ORDER_DETAIL_OPERATION_NAME = "OrderDetail"
ETA_OPERATION_NAME = "EtaForCustomerPortal"
DOCUMENTS_OPERATION_NAME = "DocumentsByShipment"

ME_QUERY = """
query MeAsThirdPartyUser {
  meAsThirdPartyUser {
    uuid
    email
    contacts {
      uuid
      displayName
      company {
        uuid
        name
        timeZone
        standardCarrierAlphaCode
        alternateStandardCarrierAlphaCode
        segment
      }
    }
  }
}
""".strip()

CUSTOMER_PORTAL_ORDERS_QUERY = """
query CustomerPortalOrders(
  $companyFilter: String
  $searchText: String
  $first: Int
  $after: String
  $orderStatusBuckets: [CustomerPortalOrderStatusBucketInput!]
  $appointmentDateFilters: DateFilterStartEnd
  $completionDateFilters: DateFilterStartEnd
  $createdAtDateFilters: DateFilterStartEnd
  $plannedDateFilters: DateFilterStartEnd
  $receivedDateFilters: DateFilterStartEnd
  $totalCount: Boolean
) {
  customerPortalOrders(
    companyFilter: $companyFilter
    searchText: $searchText
    first: $first
    after: $after
    orderStatusBuckets: $orderStatusBuckets
    appointmentDateFilters: $appointmentDateFilters
    completionDateFilters: $completionDateFilters
    createdAtDateFilters: $createdAtDateFilters
    plannedDateFilters: $plannedDateFilters
    receivedDateFilters: $receivedDateFilters
    totalCount: $totalCount
  ) {
    totalCount
    pageInfo {
      startCursor
      endCursor
      hasNextPage
      hasPreviousPage
    }
    edges {
      cursor
      node {
        ... on StandardOrderEntity {
          uuid
          name
          createdAt
          updatedAt
          status
          detailedStatusV2
          receivedDate
          isOnHand
          onHold
          osd
          refusedBy
          refNumbers
          secondaryRefNumber
          tertiaryRefNumber
          company {
            uuid
            name
            timeZone
            standardCarrierAlphaCode
            alternateStandardCarrierAlphaCode
          }
          contact {
            uuid
            displayName
          }
          standardOrderFields {
            hawb
            houseAirwayBillOfLadingNumber
            shipperBillOfLadingNumber
            masterAirwayBillOfLadingNumber
            purchaseOrderNumber
          }
        }
      }
    }
  }
}
""".strip()

ORDER_DETAIL_QUERY = """
query OrderDetail($uuid: String!) {
  order(uuid: $uuid) {
    ... on StandardOrderEntity {
      uuid
      name
      createdAt
      updatedAt
      status
      detailedStatus
      detailedStatusV2
      receivedDate
      pickedDate
      dateMarkedOnHand
      dateMarkedReceivedAtOrigin
      dateMarkedLoaded
      cancelled
      refusedDate
      refusedBy
      refusedReason
      refusedReasonCode
      isOnHand
      onHold
      osd
      hasDamage
      hasShortage
      hasDriverPod
      notes
      externalNotes
      refNumbers
      secondaryRefNumber
      tertiaryRefNumber
      ediReceivedScac
      ediServiceLevelCode
      pieceCount
      pieceCountFromPackages
      weight
      dimWeight
      totalSkids
      source
      orderSegmentType
      fulfillmentType
      service {
        uuid
        name
      }
      vehicleType {
        uuid
        name
      }
      company {
        uuid
        name
        timeZone
        standardCarrierAlphaCode
        alternateStandardCarrierAlphaCode
      }
      contact {
        uuid
        displayName
      }
      standardOrderFields {
        hawb
        houseAirwayBillOfLadingNumber
        shipperBillOfLadingNumber
        masterAirwayBillOfLadingNumber
        purchaseOrderNumber
        weightUnits
        measurementUnits
      }
      shipments {
        ... on StandardShipmentEntity {
          uuid
          name
          status
          shipmentType
          dateMarkedOfd
          dateMarkedFinalized
          hasSignedPOD
          airline
          destinationAirport
          shipperAddress {
            name
            line1
            line2
            city
            state
            zip
            country
            latitude
            longitude
            iataCode
            timeZone
          }
          consigneeAddress {
            name
            line1
            line2
            city
            state
            zip
            country
            latitude
            longitude
            iataCode
            timeZone
          }
          standardShipmentFields {
            pickupOrDelivery
            deadlineDate
            deadlineType
            deliveryDate
            expectedInboundArrivalDate
            inboundMethod
            outboundMethod
            cargoDescription
            cargoPieces
            weight
            service {
              uuid
              name
            }
          }
          legs {
            uuid
            status
            completedAt
            scheduledDate
            miles
            drivers {
              uuid
              displayName
              driverType
              status
            }
            endStop {
              ... on StandardStopEntity {
                uuid
                stopType
                status
                createdAt
                updatedAt
                appointmentTime
                endAppointmentTime
                arrivedAt
                completedAt
                driverCompletedAt
                proofOfDeliverySignee
                timeZone
                localTimeZone
                etaArrivalTime
                etaFinishTime
                etaLastUpdated
                serviceDate
                notes
                specialInstructions
                incomingCarrier
                outboundCarrier
                destinationAirport
                equipment {
                  uuid
                  name
                  type
                  subtype
                }
                address {
                  name
                  line1
                  line2
                  city
                  state
                  zip
                  country
                  latitude
                  longitude
                  iataCode
                  timeZone
                }
                routeSlot {
                  ordinal
                  route {
                    uuid
                    name
                    date
                    timeZone
                    startTime
                    lastDispatched
                    driver {
                      uuid
                      displayName
                    }
                    equipments {
                      uuid
                      name
                      type
                      subtype
                    }
                  }
                }
              }
            }
          }
        }
      }
      packages {
        uuid
        description
        quantity
        weight
        length
        width
        height
        type
        pieces {
          uuid
          status
          pickedUpAt
          deliveredAt
          markedOnHandAt
          firstOnHandAt
          damagedAt
          refusedAt
          weight
          quantity
          type
        }
      }
      orderEvents {
        uuid
        createdAt
        eventType
        message
        sourceType
        targetType
      }
    }
  }
}
""".strip()

ETA_QUERY = """
query EtaForCustomerPortal($uuid: String!) {
  etaForCustomerPortal(uuid: $uuid) {
    arrivalTime
    finishTime
  }
}
""".strip()

DOCUMENTS_QUERY = """
query DocumentsByShipment($uuid: String!) {
  shipmentV2(uuid: $uuid) {
    ... on StandardShipmentEntity {
      documents {
        uuid
        fileName
        fileType
        name
        type
        customDocumentName
        pageNumber
        createdAt
        uploadedAt
        dateUploadedFor
        signerName
        isDeleted
        notes
      }
    }
  }
}
""".strip()


def build_graphql_payload(
    query: str,
    variables: Mapping[str, Any] | None = None,
    *,
    operation_name: str | None = None,
) -> dict[str, Any]:
    """Construct a standard GraphQL HTTP JSON request body."""
    payload: dict[str, Any] = {
        "query": query,
        "variables": dict(variables) if variables else {},
    }
    if operation_name:
        payload["operationName"] = operation_name
    return payload


def unwrap_graphql_payload(payload: Any) -> dict[str, Any] | None:
    """Normalize a single or single-element batched GraphQL response body."""
    if isinstance(payload, Mapping):
        return dict(payload)
    if isinstance(payload, list) and len(payload) == 1 and isinstance(payload[0], Mapping):
        return dict(payload[0])
    return None


def _iter_graphql_errors(payload: Any) -> list[Mapping[str, Any]]:
    """Collect error dicts from single or batched GraphQL response payloads."""
    if isinstance(payload, list):
        errors: list[Mapping[str, Any]] = []
        for item in payload:
            errors.extend(_iter_graphql_errors(item))
        return errors
    if not isinstance(payload, Mapping):
        return []
    raw_errors = payload.get("errors")
    if not isinstance(raw_errors, list):
        return []
    return [err for err in raw_errors if isinstance(err, Mapping)]


def is_unauthenticated_response(payload: Any) -> bool:
    """Return True when a TryPallet GraphQL response indicates session expiry.

    TryPallet returns HTTP 200 with ``errors[].extensions.code == "UNAUTHENTICATED"``
    rather than HTTP 401 when the ``appSession`` cookie is missing or expired.
    """
    for err in _iter_graphql_errors(payload):
        extensions = err.get("extensions")
        if isinstance(extensions, Mapping):
            code = str(extensions.get("code") or "").strip().upper()
            if code == "UNAUTHENTICATED":
                return True
            original = extensions.get("originalError")
            if isinstance(original, Mapping) and original.get("statusCode") == 401:
                return True
        message = str(err.get("message") or "").strip().lower()
        if message in {"unauthorized", "unauthenticated"} or "unauthenticated" in message:
            return True
    return False


def graphql_error_messages(payload: Any) -> list[str]:
    """Extract concise human-readable error strings from a GraphQL payload."""
    messages: list[str] = []
    for err in _iter_graphql_errors(payload):
        message = str(err.get("message") or "").strip()
        extensions = err.get("extensions")
        code = ""
        if isinstance(extensions, Mapping):
            code = str(extensions.get("code") or "").strip()
        if code and message:
            messages.append(f"[{code}] {message}")
        elif message:
            messages.append(message)
        elif code:
            messages.append(f"[{code}]")
    return messages


def extract_graphql_data(payload: Any, field_name: str) -> Any:
    """Safely return ``payload['data'][field_name]`` from a single/batched payload."""
    body = unwrap_graphql_payload(payload)
    if not body:
        return None
    data = body.get("data")
    if not isinstance(data, Mapping):
        return None
    return data.get(field_name)
