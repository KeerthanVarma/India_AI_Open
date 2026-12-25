const API_PREFIX = "/backend";
const NEAR = { lat: 23.0, lng: 72.5 };
const LOCATION_PING_INTERVAL_MS = 5000;
const RIDER_TRIP_DURATION_MS = 20000;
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
    throw new Error(result.error?.message || result.message || `Request failed (${response.status})`);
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

void checkHealth();
