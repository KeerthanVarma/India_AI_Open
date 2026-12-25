const { createHmac, randomUUID } = require("node:crypto");

async function readJson(response) {
  const text = await response.text();
  if (!text) return {};
  try {
    return JSON.parse(text);
  } catch {
    return { message: text };
  }
}

module.exports = async function handler(request, response) {
  response.setHeader("Cache-Control", "no-store");
  if (request.method !== "POST") {
    response.setHeader("Allow", "POST");
    return response.status(405).json({
      error: { code: "method_not_allowed", message: "Use POST for demo payment." },
    });
  }

  const authorization = request.headers.authorization;
  const orderId = request.body?.order_id;
  const apiOrigin = process.env.TOMATO_API_ORIGIN?.replace(/\/+$/, "");
  const webhookSecret = process.env.WEBHOOK_SECRET;
  if (!authorization?.startsWith("Bearer ")) {
    return response.status(401).json({
      error: { code: "authentication_required", message: "Customer bearer token required." },
    });
  }
  if (typeof orderId !== "string" || !orderId) {
    return response.status(422).json({
      error: { code: "invalid_order_id", message: "A valid order_id is required." },
    });
  }
  if (!apiOrigin || !webhookSecret) {
    console.error("Demo payment is missing server environment configuration.");
    return response.status(500).json({
      error: { code: "payment_not_configured", message: "Demo payment is not configured." },
    });
  }

  try {
    const ownership = await fetch(`${apiOrigin}/api/support/ask`, {
      method: "POST",
      headers: { Authorization: authorization, "Content-Type": "application/json" },
      body: JSON.stringify({ order_id: orderId, question: "Where is my order?" }),
    });
    const ownershipBody = await readJson(ownership);
    if (!ownership.ok) return response.status(ownership.status).json(ownershipBody);

    const orderResponse = await fetch(`${apiOrigin}/api/orders/${encodeURIComponent(orderId)}`, {
      headers: { Authorization: authorization },
    });
    const order = await readJson(orderResponse);
    if (!orderResponse.ok) return response.status(orderResponse.status).json(order);
    if (order.payment_status === "SUCCEEDED") {
      return response.status(200).json({ received: true, already_paid: true });
    }

    const timestamp = String(Math.floor(Date.now() / 1000));
    const eventBody = JSON.stringify({
      id: `evt_demo_${randomUUID()}`,
      type: "payment.succeeded",
      data: { order_id: orderId, amount: String(order.total) },
    });
    const signature = createHmac("sha256", webhookSecret)
      .update(`${timestamp}.${eventBody}`)
      .digest("hex");
    const payment = await fetch(`${apiOrigin}/api/payments/webhook`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Signature": `t=${timestamp},v1=${signature}`,
      },
      body: eventBody,
    });
    const paymentBody = await readJson(payment);
    return response.status(payment.status).json(paymentBody);
  } catch (error) {
    console.error("Demo payment request failed.", error);
    return response.status(502).json({
      error: { code: "payment_provider_unavailable", message: "Could not reach the payment service." },
    });
  }
};
