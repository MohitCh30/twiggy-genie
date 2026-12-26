const byId = id => document.getElementById(id);
const conversation = byId("conversation");
const input = byId("message");
const activeOrders = new Map();
const rupees = new Intl.NumberFormat("en-IN", { style: "currency", currency: "INR", maximumFractionDigits: 0 });
let profile = null;
let busy = false;
let latestPreview = null;

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function button(text, className, action) {
  const node = element("button", text, className);
  node.type = "button";
  node.addEventListener("click", action);
  return node;
}

async function request(path, options = {}) {
  const init = { ...options };
  if (options.body !== undefined) {
    init.headers = { "Content-Type": "application/json" };
    init.body = JSON.stringify(options.body);
  }
  const response = await fetch(path, init);
  if (!response.ok) {
    const error = await response.json().catch(() => ({}));
    const detail = error.fields?.[0]?.message;
    throw Object.assign(new Error(detail || error.message || "Twiggy could not complete the request."),
      { status: response.status });
  }
  return response;
}

async function readEvents(response, onEvent) {
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  try {
    while (true) {
      const { value, done } = await reader.read();
      buffer += decoder.decode(value, { stream: !done });
      let boundary;
      while ((boundary = buffer.indexOf("\n\n")) >= 0) {
        const frame = buffer.slice(0, boundary);
        buffer = buffer.slice(boundary + 2);
        if (frame.startsWith("data: ")) onEvent(JSON.parse(frame.slice(6)));
      }
      if (done) break;
    }
  } finally {
    reader.releaseLock();
  }
}

function append(node) {
  byId("starter").hidden = true;
  conversation.append(node);
  conversation.scrollTop = conversation.scrollHeight;
}

function say(text, kind = "") {
  append(element("p", text, "msg " + kind));
}

function lineItem(item) {
  const node = element("div", undefined, "line");
  const row = element("div", undefined, "line-row");
  row.append(element("strong", item.quantity + " × " + item.name), element("span", rupees.format(item.subtotal)));
  const diet = item.jain_friendly ? "Jain-friendly" : { veg: "Veg", egg: "Egg", nonveg: "Non-veg" }[item.veg_type];
  const allergens = item.allergens.map(value => value.replace("_", " ")).join(", ");
  node.append(row, element("small", diet + " · Spice " + item.spice_level + "/5 · " +
    (allergens ? "Contains " + allergens : "No declared allergens")));
  return node;
}

function renderCart(cart) {
  const count = cart.items.reduce((sum, item) => sum + item.quantity, 0);
  byId("count").textContent = count;
  byId("open-cart").textContent = count ? "Cart (" + count + ")" : "Cart";
  const items = byId("cart-items");
  const total = byId("cart-total");
  items.replaceChildren(...(count ? cart.items.map(lineItem) : [element("p", "Your cart is empty.", "muted")]));
  total.replaceChildren();
  if (!count) return;
  total.append(element("strong", rupees.format(cart.total)), element("p", cart.eta_minutes + " min estimated", "muted"));
  if (cart.blockers.length) total.append(element("p", "Checkout blocked · " + cart.blockers.map(code =>
    code.toLowerCase().replaceAll("_", " ")).join(", "), "muted"));
  const review = button("Review cart", "secondary", () => send("Review my cart"));
  review.disabled = !!cart.blockers.length;
  total.append(review);
}

function discardPreview() {
  if (latestPreview) {
    latestPreview.querySelectorAll("button").forEach(control => { control.disabled = true; });
    latestPreview = null;
  }
}

function renderPreview(quote) {
  discardPreview();
  const node = element("section", undefined, "quote");
  node.dataset.ref = quote.preview_ref;
  const summary = quote.cart.restaurant_name + " · " + rupees.format(quote.cart.total);
  node.append(element("h2", "Order preview"), element("p", summary),
    ...quote.cart.items.map(lineItem),
    element("small", quote.delivery.address + " · " + quote.cart.eta_minutes + " min estimated"));
  if (quote.requires_reconfirmation) {
    node.append(element("p", "For totals above ₹2,000, Genie asks for a second approval."));
  }
  const actions = element("div", undefined, "actions");
  actions.append(
    button("Confirm", "primary", () => send("Yes", quote.preview_ref)),
    button("Decline", "secondary", () => send("No", quote.preview_ref)),
  );
  node.append(actions);
  latestPreview = node;
  append(node);
}

function showOrder(order, announce = false) {
  const id = order.order_id;
  let node = activeOrders.get(id);
  if (!node) {
    node = element("section", undefined, "order");
    activeOrders.set(id, node);
    byId("orders").prepend(node);
  }
  const previous = node.dataset.status;
  const status = order.status.replaceAll("_", " ").toLowerCase();
  node.dataset.status = order.status;
  if (order.status === "DELIVERED") byId("usual").hidden = false;
  node.replaceChildren(element("strong", order.restaurant_name + " · " + status),
    element("small", "Order " + id));
  if (["PLACED", "ACCEPTED"].includes(order.status)) {
    const actions = element("div", undefined, "actions");
    actions.append(button("Cancel order", "secondary", () => send("Cancel order " + id)));
    node.append(actions);
  }
  if (announce && previous !== order.status) say(order.restaurant_name + " · " + status);
  if (["CANCELLED", "DELIVERED"].includes(order.status)) node.stream?.close();
  return node;
}

function subscribe(order) {
  const node = showOrder(order);
  if (node.stream || ["CANCELLED", "DELIVERED"].includes(order.status)) return;
  const stream = new EventSource("/api/orders/" + encodeURIComponent(order.order_id) + "/events");
  node.stream = stream;
  const stop = () => {
    stream.close();
    node.stream = null;
  };
  const retry = () => {
    if (node.stream !== stream) return;
    stop();
    node.append(button("Retry tracking", "secondary", () => subscribe(order)));
  };
  stream.onmessage = ({ data }) => {
    const item = JSON.parse(data);
    if (item.type === "order") {
      order = item.order;
      showOrder(order, true);
    }
    else if (item.type === "error") {
      say(item.message, "error");
      retry();
    } else if (item.type === "done") stop();
  };
  // EventSource reconnects on transient errors. A closed connection requires a new subscription.
  stream.onerror = () => { if (stream.readyState === EventSource.CLOSED) retry(); };
}

async function refresh() {
  const paths = ["/api/cart", "/api/chat/pending", "/api/orders"];
  const [cart, pending, orders] = await Promise.all(paths.map(async path => (await request(path)).json()));
  renderCart(cart);
  if (pending.preview) renderPreview(pending.preview);
  orders.slice().reverse().forEach(subscribe);
}

async function send(text, ref) {
  if (busy || !text.trim()) return;
  busy = true;
  const latest = latestPreview;
  const decision = /^(yes|yes please|confirm|confirm order|haan|han|haan kar do|no|no thanks|decline|don['’]t order|do not order|nahi|nahin)[.!?]*$/i.test(text.trim());
  if (decision && !ref && latest) ref = latest.dataset.ref;
  byId("send").disabled = true;
  discardPreview();
  say(text, "user");
  input.value = "";
  const trace = element("p", "Checking your request…", "trace");
  append(trace);
  let ended = false;
  try {
    const response = await request("/api/chat", { method: "POST", body: {
      text, turn_id: crypto.randomUUID(), ...(ref && { preview_ref: ref }),
    } });
    await readEvents(response, item => {
      switch (item.type) {
        case "tool":
          if (item.phase === "start") append(element("p", item.label + "…", "trace"));
          else append(element("p", item.label, "trace"));
          break;
        case "cart": renderCart(item.cart); break;
        case "preview": renderPreview(item.preview); break;
        case "message": say(item.text); break;
        case "order": subscribe(item.order); break;
        case "usage":
          if (item.plan_source === "provider") append(element("p", "Model interpretation · " + item.model, "trace"));
          else if (item.provider_called) append(element("p", "Built-in interpreter handled this request", "trace"));
          else append(element("p", "Built-in interpreter", "trace"));
          break;
        case "error": say(item.message, "error"); break;
        case "done": ended = true; break;
      }
    });
    if (!ended) throw new Error("The stream ended early. Your cart and orders have been refreshed.");
  } catch (error) {
    say(error.message, "error");
    try { await refresh(); } catch { /* Preserve the user's last rendered state. */ }
  } finally {
    trace.remove();
    busy = false;
    byId("send").disabled = false;
    input.focus();
  }
}

async function enter() {
  profile = await (await request("/api/profile")).json();
  byId("city").textContent = profile.city;
  for (const id of ["workspace", "city", "preferences", "sign-out"]) byId(id).hidden = false;
  byId("welcome").hidden = true;
  await refresh();
}

async function signIn(path, body) {
  const target = byId("auth-error");
  target.textContent = "";
  try {
    await request(path, { method: "POST", body });
    await enter();
  } catch (error) {
    target.textContent = error.message;
  }
}

byId("demo").addEventListener("click", async event => {
  const control = event.currentTarget;
  control.disabled = true;
  await signIn("/api/demo", {});
  control.disabled = false;
});
byId("auth").addEventListener("submit", async event => {
  event.preventDefault();
  const control = event.submitter;
  const data = new FormData(event.currentTarget);
  control.disabled = true;
  await signIn("/api/" + control.value, { email: data.get("email"), password: data.get("password") });
  control.disabled = false;
});
byId("sign-out").addEventListener("click", async () => {
  try {
    await request("/api/logout", { method: "POST" });
    location.reload();
  } catch (error) {
    say(error.message, "error");
  }
});
byId("compose").addEventListener("submit", event => {
  event.preventDefault();
  send(input.value);
});
document.querySelectorAll("[data-prompt]").forEach(control => {
  control.addEventListener("click", () => send(control.dataset.prompt));
});
byId("open-cart").addEventListener("click", () => {
  byId("cart").classList.add("open");
  byId("open-cart").setAttribute("aria-expanded", "true");
  byId("close-cart").focus();
});
byId("close-cart").addEventListener("click", () => {
  byId("cart").classList.remove("open");
  byId("open-cart").setAttribute("aria-expanded", "false");
  byId("open-cart").focus();
});
byId("preferences").addEventListener("click", () => {
  const form = byId("profile");
  for (const key of ["city", "address", "lat", "lng", "diet", "budget"]) {
    form.elements.namedItem(key).value = profile[key] ?? "";
  }
  form.querySelectorAll("[name=allergens]").forEach(field => {
    field.checked = profile.allergens.includes(field.value);
  });
  byId("profile-error").textContent = "";
  byId("settings").showModal();
});
byId("close-settings").addEventListener("click", () => byId("settings").close());
byId("profile").addEventListener("submit", async event => {
  event.preventDefault();
  const data = new FormData(event.currentTarget);
  const optionalNumber = name => data.get(name) === "" ? null : Number(data.get(name));
  const changedCity = data.get("city") !== profile.city;
  const resetCoordinates = changedCity && optionalNumber("lat") === profile.lat && optionalNumber("lng") === profile.lng;
  try {
    profile = await (await request("/api/profile", { method: "PATCH", body: {
      city: data.get("city"), address: data.get("address"), diet: data.get("diet"),
      budget: optionalNumber("budget"), allergens: data.getAll("allergens"),
      lat: resetCoordinates ? null : optionalNumber("lat"),
      lng: resetCoordinates ? null : optionalNumber("lng"),
    } })).json();
    discardPreview();
    byId("city").textContent = profile.city;
    byId("settings").close();
    renderCart(await (await request("/api/cart")).json());
  } catch (error) {
    byId("profile-error").textContent = error.message;
  }
});
enter().catch(error => { if (error.status !== 401) byId("auth-error").textContent = error.message; });
