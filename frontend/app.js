const API_PREFIX = "/backend";
const NEAR = { lat: 23.0, lng: 72.5 };
const LOCATION_PING_INTERVAL_MS = 5000;
const RIDER_TRIP_DURATION_MS = 20000;
const OPS_TOKEN_STORAGE_KEY = "tomato-live-admin-token";
const $ = (id) => document.getElementById(id);

let actors = null;
let activeOrder = null;
let rider = null;
let riderToken = null;
let eventController = null;
let eventTotal = 0;
let riderMovementTimer = null;
let riderMovementStartedAt = null;
let riderMovementProgress = 0;
let locationPingInFlight = false;
let riderLocation = { latitude: NEAR.lat, longitude: NEAR.lng };
let riderRouteOrigin = { ...riderLocation };
let opsToken = "";
let opsPollTimer = null;
let opsRefreshInFlight = false;
let opsMap = null;
let opsMapLayers = null;
let opsMapMarkers = new Map();
let opsMapViewSet = false;
let opsDashboardData = null;

try {
  opsToken = sessionStorage.getItem(OPS_TOKEN_STORAGE_KEY) || "";
} catch {
  // The admin token can still be entered manually if browser storage is disabled.
}

function updateRiderControls() {
  const assigned = Boolean(activeOrder?.rider_id && rider && riderToken);
  const status = activeOrder?.status;
  $("pickup-order").disabled = !(assigned && status === "READY");
  $("move-rider").disabled = !(assigned && status === "PICKED_UP") || riderMovementProgress >= 1;
  $("complete-delivery").disabled = !(
    assigned &&
    status === "PICKED_UP" &&
    riderMovementProgress >= 1
  );

  if (riderMovementProgress >= 1) {
    $("move-rider").textContent = "Route complete";
  } else if (riderMovementTimer !== null) {
    $("move-rider").textContent = "Pause rider movement";
  } else if (riderMovementProgress > 0) {
    $("move-rider").textContent = "Resume rider movement";
  } else {
    $("move-rider").textContent = "Start rider movement";
  }
}

function updateOrderStatus(status) {
  if (activeOrder) activeOrder.status = status;
  if (status === "DELIVERED" || status === "CANCELLED") stopRiderMovement();
  for (const id of ["order-status", "tracking-status"]) {
    const node = $(id);
    node.textContent = status;
    node.dataset.status = status;
  }

  const stages = [...$("workflow-steps").querySelectorAll(".workflow-step")];
  const currentIndex = {
    PLACED: 0,
    ACCEPTED: 1,
    READY: 2,
    PICKED_UP: 3,
    DELIVERED: 4,
  }[status];
  stages.forEach((stage, index) => {
    stage.classList.toggle("complete", currentIndex !== undefined && index < currentIndex);
    stage.classList.toggle("active", currentIndex !== undefined && index === currentIndex);
  });
  updateRiderControls();
  setBusy(false);
}

function updateRiderPosition(location) {
  const latitude = Number(location.latitude);
  const longitude = Number(location.longitude);
  if (!Number.isFinite(latitude) || !Number.isFinite(longitude)) return;
  riderLocation = { latitude, longitude };

  const origin = riderRouteOrigin;
  const deliveryLatitude = activeOrder?.latitude ?? NEAR.lat;
  const deliveryLongitude = activeOrder?.longitude ?? NEAR.lng;
  const latitudeSpan = Math.max(Math.abs(deliveryLatitude - origin.latitude), 0.001);
  const longitudeSpan = Math.max(Math.abs(deliveryLongitude - origin.longitude), 0.001);
  const x = Math.max(12, Math.min(88, 14 + ((longitude - (origin.longitude - longitudeSpan * 0.2)) / (longitudeSpan * 1.4)) * 72));
  const y = Math.max(12, Math.min(88, 86 - ((latitude - (origin.latitude - latitudeSpan * 0.2)) / (latitudeSpan * 1.4)) * 72));
  const marker = $("map-rider");
  marker.style.left = `${x}%`;
  marker.style.top = `${y}%`;
  $("tracking-map").classList.add("has-rider");
  $("map-location").textContent = `${latitude.toFixed(4)}, ${longitude.toFixed(4)}`;

  const heroMarker = $("hero-rider-marker");
  heroMarker.style.left = `${x}%`;
  heroMarker.style.top = `${y}%`;
}

function resetTrackingView() {
  stopRiderMovement(true);
  eventTotal = 0;
  const eventList = $("event-list");
  eventList.replaceChildren();
  const emptyEvent = document.createElement("li");
  emptyEvent.className = "empty-event";
  emptyEvent.textContent = "Live order events will appear here.";
  eventList.append(emptyEvent);
  $("event-count").textContent = "0 events";
  $("tracking-eta").textContent = "—";
  $("hero-eta").textContent = "--";
  $("rider-id").textContent = "Not assigned";
  $("tracking-map").classList.remove("has-rider");
  $("map-location").textContent = "Waiting for rider assignment";
  $("map-rider").style.removeProperty("left");
  $("map-rider").style.removeProperty("top");
  $("hero-rider-marker").style.removeProperty("left");
  $("hero-rider-marker").style.removeProperty("top");
  $("support-answer").textContent = "Create a demo order to ask about it.";
  $("support-answer").classList.remove("has-answer");
  updateRiderControls();
}

function setMessage(message, kind = "") {
  const node = $("workflow-message");
  node.textContent = message;
  node.className = `notice ${kind}`.trim();
}

function setBusy(busy) {
  const apiReady = $("service-label").textContent === "API online";
  const orderInProgress =
    activeOrder && !["DELIVERED", "CANCELLED"].includes(activeOrder.status);
  $("run-demo").disabled = busy || !apiReady || orderInProgress;
  $("create-order").disabled = busy || !apiReady || orderInProgress;
}

async function api(path, { token, method = "GET", body, signal, extraHeaders = {} } = {}) {
  const headers = {};
  if (token) headers.Authorization = `Bearer ${token}`;
  if (body !== undefined) headers["Content-Type"] = "application/json";
  Object.assign(headers, extraHeaders);
  const response = await fetch(`${API_PREFIX}${path}`, {
    method,
    headers,
    body: body === undefined ? undefined : JSON.stringify(body),
    signal,
  });
  const raw = await response.text();
  let result = {};
  if (raw) {
    try {
      result = JSON.parse(raw);
    } catch {
      result = { message: raw };
    }
  }
  if (!response.ok) {
    const error = new Error(result.error?.message || result.message || `Request failed (${response.status})`);
    error.status = response.status;
    throw error;
  }
  return result;
}

function pause(ms, signal) {
  return new Promise((resolve) => {
    if (!signal) {
      setTimeout(resolve, ms);
      return;
    }
    if (signal.aborted) {
      resolve();
      return;
    }

    const finish = () => {
      clearTimeout(timeout);
      signal.removeEventListener("abort", finish);
      resolve();
    };
    const timeout = setTimeout(finish, ms);
    signal.addEventListener("abort", finish, { once: true });
  });
}

function recordEvent(message) {
  const list = $("event-list");
  const empty = list.querySelector(".empty-event");
  if (empty) empty.remove();
  const item = document.createElement("li");
  item.textContent = `${new Date().toLocaleTimeString()}  ${message}`;
  list.prepend(item);
  eventTotal += 1;
  $("event-count").textContent = `${eventTotal} ${eventTotal === 1 ? "event" : "events"}`;
}

function applyOrderData(order) {
  if (activeOrder?.id === order.id) activeOrder = { ...activeOrder, ...order };
  $("order-summary").hidden = false;
  $("order-id").textContent = order.id;
  updateOrderStatus(order.status);
  $("order-total").textContent = `₹${Number(order.total).toFixed(2)}`;
  if (order.rider_id) $("rider-id").textContent = `${order.rider_id.slice(0, 8)}…`;
  $("dispatch-label").textContent = order.rider_id ? "Rider assigned" : `Order ${order.status.toLowerCase()}`;
  updateRiderControls();
}

function applyTrackingEvent(event) {
  if (event.status) updateOrderStatus(event.status);
  if (event.rider) {
    if (activeOrder) activeOrder.rider_id = event.rider.id;
    const riderActivity = activeOrder?.status === "PICKED_UP"
      ? "is en route"
      : activeOrder?.status === "DELIVERED"
        ? "has delivered"
        : "is assigned";
    $("dispatch-label").textContent = `Rider ${event.rider.id.slice(0, 8)}… ${riderActivity}`;
    updateRiderPosition(event.rider);
    updateRiderControls();
  }
  if (event.eta_minutes !== undefined) {
    $("tracking-eta").textContent = `${event.eta_minutes} min`;
    $("hero-eta").textContent = `${event.eta_minutes}m`;
  }
  recordEvent(`${event.type || "order_update"}${event.status ? ` · ${event.status}` : ""}${event.eta_minutes !== undefined ? ` · ETA ${event.eta_minutes} min` : ""}`);
}

async function startTracking(orderId, token) {
  if (eventController) eventController.abort();
  const controller = new AbortController();
  eventController = controller;
  $("stream-state").classList.remove("connected");
  $("stream-state").innerHTML = "<span></span> CONNECTING";
  let lastEventId = "";
  let retryDelay = 500;
  let interrupted = false;

  while (!controller.signal.aborted) {
    try {
      const headers = { Authorization: `Bearer ${token}` };
      if (lastEventId) headers["Last-Event-ID"] = lastEventId;
      const response = await fetch(`${API_PREFIX}/api/orders/${encodeURIComponent(orderId)}/track`, {
        headers,
        signal: controller.signal,
      });
      if (!response.ok || !response.body) {
        const error = new Error(`Tracking stream failed (${response.status})`);
        if (response.status >= 400 && response.status < 500 && response.status !== 429) {
          $("stream-state").classList.remove("connected");
          $("stream-state").innerHTML = "<span></span> STREAM INTERRUPTED";
          recordEvent(error.message);
          return;
        }
        throw error;
      }

      $("stream-state").classList.add("connected");
      $("stream-state").innerHTML = "<span></span> LIVE STREAM";
      if (interrupted) recordEvent("Tracking stream reconnected.");
      interrupted = false;
      retryDelay = 500;

      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";
      let frameId = null;
      let frameData = [];
      while (!controller.signal.aborted) {
        const { value, done } = await reader.read();
        if (done) throw new Error("Tracking stream closed unexpectedly.");
        buffer += decoder.decode(value, { stream: true });
        const lines = buffer.split("\n");
        buffer = lines.pop() || "";
        for (const rawLine of lines) {
          const line = rawLine.endsWith("\r") ? rawLine.slice(0, -1) : rawLine;
          if (line === "") {
            if (frameData.length) {
              try {
                applyTrackingEvent(JSON.parse(frameData.join("\n")));
                if (frameId !== null) lastEventId = frameId;
              } catch (error) {
                recordEvent(`Could not parse tracking event: ${error.message}`);
              }
            }
            frameId = null;
            frameData = [];
            continue;
          }
          if (line.startsWith(":")) continue;

          const separator = line.indexOf(":");
          const field = separator === -1 ? line : line.slice(0, separator);
          let fieldValue = separator === -1 ? "" : line.slice(separator + 1);
          if (fieldValue.startsWith(" ")) fieldValue = fieldValue.slice(1);
          if (field === "id" && !fieldValue.includes("\0")) frameId = fieldValue;
          if (field === "data") frameData.push(fieldValue);
        }
      }
    } catch (error) {
      if (controller.signal.aborted) return;
      if (!interrupted) recordEvent(`Tracking stream interrupted: ${error.message}`);
      interrupted = true;
      $("stream-state").classList.remove("connected");
      $("stream-state").innerHTML = "<span></span> RECONNECTING";
      await pause(retryDelay, controller.signal);
      retryDelay = Math.min(retryDelay * 2, 5000);
    }
  }
}

async function makeDemoOrder() {
  if (!actors) {
    actors = await api("/api/eval/actors", {
      method: "POST",
      body: { riders: 1, restaurants: 1, customers: 1, near: NEAR, rider_capacity: 2 },
    });
    rider = actors.riders[0];
    riderToken = rider.token;
    riderLocation = { latitude: NEAR.lat, longitude: NEAR.lng };
    riderRouteOrigin = { ...riderLocation };
    setMessage("Test actors are ready. Creating your order…", "success");
  }

  const quantity = Number($("item-quantity").value);
  const unitPrice = Number($("item-price").value);
  const latitude = Number($("delivery-latitude").value);
  const longitude = Number($("delivery-longitude").value);
  if (!Number.isInteger(quantity) || quantity < 1 || quantity > 50 || !Number.isFinite(unitPrice) || unitPrice <= 0) {
    throw new Error("Enter a valid quantity and unit price.");
  }
  if (!Number.isFinite(latitude) || latitude < -90 || latitude > 90 || !Number.isFinite(longitude) || longitude < -180 || longitude > 180) {
    throw new Error("Enter valid delivery coordinates.");
  }

  const order = await api("/api/orders", {
    method: "POST",
    token: actors.customers[0].token,
    extraHeaders: { "Idempotency-Key": `tomato-demo-${crypto.randomUUID()}` },
    body: {
      restaurant_id: actors.restaurants[0].id,
      items: [{ name: $("item-name").value.trim() || "Tomato special", quantity, unit_price: unitPrice.toFixed(2) }],
      delivery_address: { lat: latitude, lng: longitude },
    },
  });
  riderRouteOrigin = { ...riderLocation };
  activeOrder = { ...order, latitude, longitude };
  resetTrackingView();
  applyOrderData(order);
  $("ask-support").disabled = false;
  $("copy-token").disabled = false;
  updateRiderControls();
  void startTracking(order.id, actors.customers[0].token);

  setMessage("Payment is being confirmed by the server-side mock provider…");
  const paymentResponse = await fetch("/api/demo-payment", {
    method: "POST",
    headers: {
      Authorization: `Bearer ${actors.customers[0].token}`,
      "Content-Type": "application/json",
    },
    body: JSON.stringify({ order_id: order.id }),
  });
  const paymentResult = await paymentResponse.json();
  if (!paymentResponse.ok) {
    throw new Error(paymentResult.error?.message || "Mock payment could not be confirmed.");
  }
  for (const status of ["ACCEPTED", "READY"]) {
    const updated = await api(`/api/orders/${order.id}/status`, {
      method: "POST",
      token: actors.restaurants[0].token,
      body: { status },
    });
    applyOrderData(updated);
  }

  setMessage("Order is ready. Waiting for the nearest rider offer…");
  for (let attempt = 0; attempt < 45; attempt += 1) {
    const response = await api(`/api/riders/${rider.id}/offers`, { token: rider.token });
    const offer = response.offers.find((candidate) => candidate.order_id === order.id);
    if (offer) {
      const accepted = await api(`/api/riders/${rider.id}/offers/${offer.offer_id}/accept`, {
        method: "POST",
        token: rider.token,
        body: {},
      });
      activeOrder.rider_id = accepted.rider_id;
      $("rider-id").textContent = `${accepted.rider_id.slice(0, 8)}…`;
      updateRiderControls();
      setMessage("Rider accepted the offer. Live tracking is connected.", "success");
      return;
    }
    await pause(1000);
  }
  throw new Error("No rider offer arrived within 45 seconds. Check dispatch worker status and rider freshness.");
}

async function runDemo() {
  setBusy(true);
  try {
    if (!actors) setMessage("Creating a customer, restaurant, and rider…");
    await makeDemoOrder();
  } catch (error) {
    setMessage(error.message, "error");
    recordEvent(`error · ${error.message}`);
  } finally {
    setBusy(false);
  }
}

async function sendRiderPing() {
  if (!activeOrder || !rider || !riderToken || activeOrder.status !== "PICKED_UP") return;
  if (riderMovementTimer !== null) {
    stopRiderMovement();
    updateRiderControls();
    setMessage("Rider movement paused. Resume to continue sending location pings.");
    return;
  }
  if (riderMovementProgress >= 1) return;

  riderMovementStartedAt =
    Date.now() - riderMovementProgress * RIDER_TRIP_DURATION_MS;
  riderMovementTimer = setInterval(
    () => void postRiderLocation(),
    LOCATION_PING_INTERVAL_MS,
  );
  updateRiderControls();
  setMessage("Rider route started. Location pings are sent every 5 seconds.", "success");
  await postRiderLocation();
}

function stopRiderMovement(resetProgress = false) {
  if (riderMovementTimer !== null) clearInterval(riderMovementTimer);
  riderMovementTimer = null;
  riderMovementStartedAt = null;
  if (resetProgress) riderMovementProgress = 0;
}

async function postRiderLocation() {
  if (!activeOrder || !rider || !riderToken || riderMovementStartedAt === null || locationPingInFlight) return;
  const orderId = activeOrder.id;
  const progress = Math.min(
    1,
    Math.max(0, (Date.now() - riderMovementStartedAt) / RIDER_TRIP_DURATION_MS),
  );
  const origin = { ...riderRouteOrigin };
  const latitude = origin.latitude + (activeOrder.latitude - origin.latitude) * progress;
  const longitude = origin.longitude + (activeOrder.longitude - origin.longitude) * progress;
  locationPingInFlight = true;
  try {
    await api(`/api/riders/${rider.id}/location`, {
      method: "POST",
      token: riderToken,
      body: { latitude, longitude },
    });
    if (activeOrder?.id !== orderId) return;
    riderLocation = { latitude, longitude };
    riderMovementProgress = progress;
    if (progress >= 1) {
      stopRiderMovement();
      setMessage("Rider reached the delivery location. Complete the delivery to finish.", "success");
    }
    updateRiderControls();
  } catch (error) {
    if (activeOrder?.id !== orderId) return;
    stopRiderMovement();
    updateRiderControls();
    setMessage(error.message, "error");
  } finally {
    locationPingInFlight = false;
  }
}

async function markPickedUp() {
  if (!activeOrder || !riderToken || activeOrder.status !== "READY") return;
  $("pickup-order").disabled = true;
  try {
    const updated = await api(`/api/orders/${activeOrder.id}/status`, {
      method: "POST",
      token: riderToken,
      body: { status: "PICKED_UP" },
    });
    riderMovementProgress = 0;
    applyOrderData(updated);
    setMessage("Order picked up. Start rider movement to send GPS updates.", "success");
  } catch (error) {
    setMessage(error.message, "error");
    updateRiderControls();
  }
}

async function completeDelivery() {
  if (
    !activeOrder ||
    !rider ||
    !riderToken ||
    activeOrder.status !== "PICKED_UP" ||
    riderMovementProgress < 1
  ) return;
  $("complete-delivery").disabled = true;
  try {
    const updated = await api(`/api/orders/${activeOrder.id}/status`, {
      method: "POST",
      token: riderToken,
      body: { status: "DELIVERED" },
    });
    applyOrderData(updated);
    setMessage("Delivery completed.", "success");
  } catch (error) {
    setMessage(error.message, "error");
    updateRiderControls();
  }
}

async function askSupport() {
  if (!activeOrder || !actors) return;
  $("ask-support").disabled = true;
  $("support-answer").textContent = "Looking up order data…";
  try {
    const result = await api("/api/support/ask", {
      method: "POST",
      token: actors.customers[0].token,
      body: { order_id: activeOrder.id, question: $("support-question").value },
    });
    $("support-answer").textContent = result.answer;
    $("support-answer").classList.add("has-answer");
  } catch (error) {
    $("support-answer").textContent = error.message;
    $("support-answer").classList.add("has-answer");
  } finally {
    $("ask-support").disabled = false;
  }
}

async function checkHealth() {
  const pill = $("service-label").parentElement;
  try {
    await api("/health");
    pill.classList.add("online");
    pill.classList.remove("offline");
    $("service-label").textContent = "API online";
    setBusy(false);
    setMessage("API connected. Ready to create a demo order.", "success");
  } catch {
    pill.classList.add("offline");
    pill.classList.remove("online");
    $("service-label").textContent = "API waking";
    $("run-demo").disabled = true;
    $("create-order").disabled = true;
    setMessage("The API is waking up. Try again in a few seconds.");
  }
}

function setOpsStatus(message, state = "locked") {
  const node = $("ops-status");
  node.dataset.state = state;
  node.lastChild.textContent = ` ${message}`;
}

function setOpsMessage(message, kind = "") {
  const node = $("ops-message");
  node.textContent = message;
  node.className = `ops-message ${kind}`.trim();
}

function formatOpsDate(value) {
  if (!value) return "—";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "—" : date.toLocaleString();
}

function formatCoordinates(latitude, longitude) {
  if (!Number.isFinite(Number(latitude)) || !Number.isFinite(Number(longitude))) {
    return "Location not recorded";
  }
  return `${Number(latitude).toFixed(5)}, ${Number(longitude).toFixed(5)}`;
}

function makeMapPopup(title, detailLines) {
  const popup = document.createElement("div");
  const heading = document.createElement("strong");
  heading.textContent = title;
  popup.append(heading);
  for (const line of detailLines) {
    const detail = document.createElement("div");
    detail.textContent = line;
    popup.append(detail);
  }
  return popup;
}

function initializeOpsMap() {
  if (opsMap) return true;
  const container = $("ops-map");
  if (!window.L) {
    container.textContent = "The live map library did not load. Order and rider tables are still available.";
    container.classList.add("ops-map-unavailable");
    return false;
  }
  opsMap = window.L.map(container, { scrollWheelZoom: false }).setView([23.0225, 72.5714], 12);
  window.L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", {
    maxZoom: 19,
    attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors',
  }).addTo(opsMap);
  opsMapLayers = window.L.featureGroup().addTo(opsMap);
  return true;
}

function updateOpsMap(data) {
  if (!initializeOpsMap()) return;
  opsMapLayers.clearLayers();
  opsMapMarkers = new Map();
  const points = [];

  for (const riderInfo of data.riders) {
    const latitude = Number(riderInfo.latitude);
    const longitude = Number(riderInfo.longitude);
    if (!Number.isFinite(latitude) || !Number.isFinite(longitude)) continue;
    const online = Boolean(riderInfo.online);
    const marker = window.L.circleMarker([latitude, longitude], {
      radius: 8,
      color: "#ffffff",
      weight: 2,
      fillColor: online ? "#23814f" : "#89938d",
      fillOpacity: 1,
    });
    marker.bindPopup(makeMapPopup(`Rider ${riderInfo.id.slice(0, 8)}`, [
      online ? "Online" : "Offline / stale",
      `Load ${riderInfo.active_orders} / capacity ${riderInfo.capacity}`,
      formatCoordinates(latitude, longitude),
      `Last ping: ${formatOpsDate(riderInfo.last_seen_at)}`,
    ]));
    marker.addTo(opsMapLayers);
    opsMapMarkers.set(`rider:${riderInfo.id}`, marker);
    points.push([latitude, longitude]);
  }

  for (const order of data.orders) {
    const latitude = Number(order.delivery_latitude);
    const longitude = Number(order.delivery_longitude);
    if (!Number.isFinite(latitude) || !Number.isFinite(longitude)) continue;
    const marker = window.L.circleMarker([latitude, longitude], {
      radius: 6,
      color: "#ffffff",
      weight: 2,
      fillColor: "#eb715d",
      fillOpacity: 1,
    });
    marker.bindPopup(makeMapPopup(`Order ${order.id.slice(0, 8)}`, [
      `Status: ${order.status}`,
      `Total: ₹${Number(order.total).toFixed(2)}`,
      order.rider_id ? `Rider: ${order.rider_id.slice(0, 8)}` : "Rider: not assigned",
      formatCoordinates(latitude, longitude),
    ]));
    marker.addTo(opsMapLayers);
    opsMapMarkers.set(`order:${order.id}`, marker);
    points.push([latitude, longitude]);
  }

  if (!opsMapViewSet && points.length) {
    if (points.length > 1) opsMap.fitBounds(window.L.latLngBounds(points), { padding: [30, 30], maxZoom: 14 });
    else opsMap.setView(points[0], 14);
    opsMapViewSet = true;
  }
  window.requestAnimationFrame(() => opsMap.invalidateSize());
}

function updateOpsRiderList(riders) {
  const list = $("ops-rider-list");
  list.replaceChildren();
  $("ops-rider-count").textContent = `${riders.length} ${riders.length === 1 ? "rider" : "riders"}`;
  if (!riders.length) {
    const empty = document.createElement("p");
    empty.className = "ops-empty";
    empty.textContent = "No rider records found.";
    list.append(empty);
    return;
  }

  for (const riderInfo of riders) {
    const card = document.createElement("button");
    card.type = "button";
    card.className = "ops-rider-row";
    card.title = "Show rider on map";
    const identity = document.createElement("span");
    identity.className = "ops-rider-identity";
    const dot = document.createElement("i");
    dot.className = riderInfo.online ? "ops-online-dot" : "ops-offline-dot";
    const name = document.createElement("strong");
    name.textContent = `Rider ${riderInfo.id.slice(0, 8)}`;
    identity.append(dot, name);
    const state = document.createElement("span");
    state.className = riderInfo.online ? "ops-rider-state online" : "ops-rider-state";
    state.textContent = riderInfo.online ? "ONLINE" : "OFFLINE";
    const load = document.createElement("span");
    load.className = "ops-rider-load";
    load.textContent = `${riderInfo.active_orders} / ${riderInfo.capacity} active orders`;
    const location = document.createElement("span");
    location.className = "ops-rider-location";
    location.textContent = formatCoordinates(riderInfo.latitude, riderInfo.longitude);
    card.append(identity, state, load, location);
    card.addEventListener("click", () => {
      const marker = opsMapMarkers.get(`rider:${riderInfo.id}`);
      if (marker && opsMap) {
        opsMap.setView(marker.getLatLng(), Math.max(opsMap.getZoom(), 14));
        marker.openPopup();
      }
    });
    list.append(card);
  }
}

function renderOpsOrders(orders) {
  const body = $("ops-order-rows");
  const selectedStatus = $("ops-order-filter").value;
  const visibleOrders = selectedStatus === "ALL"
    ? orders
    : orders.filter((order) => order.status === selectedStatus);
  body.replaceChildren();

  if (!visibleOrders.length) {
    const row = document.createElement("tr");
    const cell = document.createElement("td");
    cell.colSpan = 6;
    cell.className = "ops-empty";
    cell.textContent = selectedStatus === "ALL" ? "No orders found." : `No ${selectedStatus} orders in the latest 100.`;
    row.append(cell);
    body.append(row);
    return;
  }

  for (const order of visibleOrders) {
    const row = document.createElement("tr");
    row.className = "ops-order-row";
    row.title = "Show delivery location on map";
    const orderCell = document.createElement("td");
    const orderId = document.createElement("strong");
    orderId.textContent = order.id.slice(0, 8);
    const customerId = document.createElement("small");
    customerId.textContent = `Customer ${order.customer_id.slice(0, 8)}`;
    orderCell.append(orderId, customerId);
    const timeCell = document.createElement("td");
    timeCell.textContent = formatOpsDate(order.created_at);
    const itemsCell = document.createElement("td");
    const items = Array.isArray(order.items) ? order.items : [];
    itemsCell.textContent = items.map((item) => `${item.quantity} × ${item.name}`).join(", ") || "No item details";
    const totalCell = document.createElement("td");
    totalCell.textContent = `₹${Number(order.total).toFixed(2)}`;
    const statusCell = document.createElement("td");
    const status = document.createElement("span");
    status.className = "status-chip";
    status.dataset.status = order.status;
    status.textContent = order.status;
    statusCell.append(status);
    const riderCell = document.createElement("td");
    riderCell.textContent = order.rider_id ? order.rider_id.slice(0, 8) : "—";
    row.append(orderCell, timeCell, itemsCell, totalCell, statusCell, riderCell);
    row.addEventListener("click", () => {
      const marker = opsMapMarkers.get(`order:${order.id}`);
      if (marker && opsMap) {
        opsMap.setView(marker.getLatLng(), Math.max(opsMap.getZoom(), 14));
        marker.openPopup();
      }
    });
    body.append(row);
  }
}

function renderOpsDashboard(data) {
  opsDashboardData = data;
  const { summary, orders, riders } = data;
  $("ops-active-orders").textContent = summary.active_orders;
  $("ops-unassigned").textContent = summary.unassigned_ready;
  $("ops-in-transit").textContent = summary.in_transit;
  $("ops-online-riders").textContent = summary.online_riders;
  $("ops-rider-total").textContent = `${summary.total_riders} total riders`;
  $("ops-refresh-time").textContent = `Updated ${formatOpsDate(data.generated_at)} · ${summary.active_orders} active orders`;
  $("ops-order-note").textContent = `Showing ${orders.length} newest orders. Active-order and fleet counts cover the full service.`;
  updateOpsMap(data);
  updateOpsRiderList(riders);
  renderOpsOrders(orders);
}

function startOpsPolling() {
  if (opsPollTimer !== null) clearInterval(opsPollTimer);
  opsPollTimer = window.setInterval(() => {
    if (document.visibilityState === "visible") void refreshOps();
  }, 5000);
}

function clearOpsDisplay() {
  $("ops-active-orders").textContent = "—";
  $("ops-unassigned").textContent = "—";
  $("ops-in-transit").textContent = "—";
  $("ops-online-riders").textContent = "—";
  $("ops-rider-total").textContent = "— total riders";
  $("ops-refresh-time").textContent = "Waiting for first update";
  $("ops-rider-count").textContent = "0 riders";
  $("ops-rider-list").replaceChildren();
  $("ops-order-rows").replaceChildren();
  if (opsMapLayers) opsMapLayers.clearLayers();
  opsMapMarkers = new Map();
  opsDashboardData = null;
}

async function refreshOps() {
  if (!opsToken || opsRefreshInFlight) return;
  opsRefreshInFlight = true;
  $("refresh-ops").disabled = true;
  try {
    const data = await api("/api/ops/dashboard?limit=100", { token: opsToken });
    renderOpsDashboard(data);
    $("ops-live-error").hidden = true;
    setOpsStatus("LIVE · AUTO-REFRESH ON", "live");
  } catch (error) {
    $("ops-live-error").hidden = false;
    $("ops-live-error").textContent = `Live data could not be refreshed: ${error.message}`;
    if (error.status === 401 || error.status === 403) {
      opsToken = "";
      try { sessionStorage.removeItem(OPS_TOKEN_STORAGE_KEY); } catch { /* Storage may be disabled. */ }
      if (opsPollTimer !== null) clearInterval(opsPollTimer);
      opsPollTimer = null;
      $("ops-content").hidden = true;
      $("ops-auth").hidden = false;
      clearOpsDisplay();
      setOpsStatus("ADMIN TOKEN REJECTED", "error");
    } else {
      setOpsStatus("DATA MAY BE STALE", "warning");
    }
  } finally {
    opsRefreshInFlight = false;
    $("refresh-ops").disabled = !opsToken;
  }
}

async function connectOps(token) {
  const button = $("connect-ops");
  button.disabled = true;
  setOpsMessage("Verifying admin access…");
  setOpsStatus("CONNECTING", "loading");
  try {
    const data = await api("/api/ops/dashboard?limit=100", { token });
    opsToken = token;
    let storageWarning = "";
    try {
      sessionStorage.setItem(OPS_TOKEN_STORAGE_KEY, token);
    } catch {
      storageWarning = " Browser session storage is unavailable; keep this tab open.";
    }
    $("ops-auth").hidden = true;
    $("ops-content").hidden = false;
    $("refresh-ops").disabled = false;
    $("ops-live-error").hidden = true;
    renderOpsDashboard(data);
    setOpsStatus("LIVE · AUTO-REFRESH ON", "live");
    setOpsMessage(`Connected to live API data.${storageWarning}`, storageWarning ? "warning" : "success");
    startOpsPolling();
  } catch (error) {
    setOpsStatus(error.status === 401 || error.status === 403 ? "ACCESS DENIED" : "API UNAVAILABLE", "error");
    setOpsMessage(error.message, "error");
    throw error;
  } finally {
    button.disabled = false;
  }
}

function disconnectOps() {
  opsToken = "";
  if (opsPollTimer !== null) clearInterval(opsPollTimer);
  opsPollTimer = null;
  try { sessionStorage.removeItem(OPS_TOKEN_STORAGE_KEY); } catch { /* Storage may be disabled. */ }
  $("ops-content").hidden = true;
  $("ops-auth").hidden = false;
  $("ops-token").value = "";
  $("ops-live-error").hidden = true;
  clearOpsDisplay();
  setOpsStatus("ADMIN ACCESS REQUIRED", "locked");
  setOpsMessage("Disconnected. Live operational data is no longer shown.");
}

async function bootstrapOpsAdmin() {
  const bootstrapToken = $("bootstrap-token").value.trim();
  if (!bootstrapToken) {
    setOpsMessage("Enter the one-time backend bootstrap token.", "error");
    return;
  }
  const button = $("bootstrap-admin");
  button.disabled = true;
  setOpsMessage("Verifying admin setup / recovery key…");
  try {
    const options = {
      method: "POST",
      extraHeaders: { "X-Bootstrap-Token": bootstrapToken },
    };
    let result;
    try {
      result = await api("/api/auth/admin-session", options);
    } catch (error) {
      if (error.status !== 404) throw error;
      result = await api("/api/auth/bootstrap-admin", options);
    }
    $("bootstrap-token").value = "";
    $("ops-token").value = "";
    await connectOps(result.token);
    $("ops-token").value = result.token;
    const notice = $("ops-live-error");
    notice.className = "ops-message success";
    notice.textContent = "Admin session ready. Copy and store the seven-day token securely, or use the backend recovery key later.";
    notice.hidden = false;
  } catch (error) {
    setOpsMessage(error.message, "error");
  } finally {
    button.disabled = false;
  }
}

$("run-demo").addEventListener("click", runDemo);
$("create-order").addEventListener("click", runDemo);
$("pickup-order").addEventListener("click", markPickedUp);
$("move-rider").addEventListener("click", sendRiderPing);
$("complete-delivery").addEventListener("click", completeDelivery);
$("ask-support").addEventListener("click", askSupport);
$("copy-token").addEventListener("click", async () => {
  if (!actors?.customers[0]?.token) return;
  try {
    await navigator.clipboard.writeText(actors.customers[0].token);
    setMessage("Customer token copied. Treat it like a password.", "success");
  } catch {
    setMessage("Clipboard access was blocked by the browser.", "error");
  }
});
$("connect-ops").addEventListener("click", () => {
  const token = $("ops-token").value.trim();
  if (!token) {
    setOpsMessage("Paste an admin bearer token to connect.", "error");
    return;
  }
  void connectOps(token).catch(() => {});
});
$("bootstrap-admin").addEventListener("click", bootstrapOpsAdmin);
$("refresh-ops").addEventListener("click", () => void refreshOps());
$("disconnect-ops").addEventListener("click", disconnectOps);
$("ops-order-filter").addEventListener("change", () => {
  if (opsDashboardData) renderOpsOrders(opsDashboardData.orders);
});
$("fit-ops-map").addEventListener("click", () => {
  if (!opsMap || !opsMapLayers.getLayers().length) return;
  opsMap.fitBounds(opsMapLayers.getBounds(), { padding: [30, 30], maxZoom: 14 });
});
$("copy-admin-token").addEventListener("click", async () => {
  if (!opsToken) return;
  try {
    await navigator.clipboard.writeText(opsToken);
    setOpsMessage("Admin token copied. Store it securely; anyone with it can view operational data.", "success");
  } catch {
    $("ops-live-error").hidden = false;
    $("ops-live-error").textContent = "Clipboard access was blocked. Re-enter your token after this tab closes.";
  }
});

void checkHealth();
if (opsToken) void connectOps(opsToken).catch(() => {});
