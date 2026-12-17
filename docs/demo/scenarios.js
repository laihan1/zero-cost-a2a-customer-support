"use strict";

// Each step describes a scripted event and the agents involved.
const scenarios = {
  support: {
    message: "What are your opening hours?",
    route: ["Supervisor", "Support"],
    steps: [
      { agents: ["Supervisor"], text: "Supervisor receives the customer message." },
      { agents: ["Supervisor", "Support"], text: "Supervisor selects Support using the default keyword route." },
      { agents: ["Support"], text: "Support reads the opening-hours FAQ." },
      { agents: ["Support", "Supervisor"], text: "Supervisor returns the FAQ response." },
    ],
    response: "Our business hours are Monday to Friday, 9 AM to 6 PM.",
  },
  order: {
    message: "Can you track order ORD001?",
    route: ["Supervisor", "Order"],
    steps: [
      { agents: ["Supervisor"], text: "Supervisor receives the customer message." },
      { agents: ["Supervisor", "Order"], text: "Supervisor selects Order using the order keyword." },
      { agents: ["Order"], text: "Order finds ORD001 in the mock records. Status: Shipped." },
      { agents: ["Order", "Supervisor"], text: "Supervisor returns the mock order status." },
    ],
    response: "Order ORD001 is marked as shipped in the demo records.",
  },
  refund: {
    message: "Can I get a refund for order ORD003?",
    route: ["Supervisor", "Refund", "Order", "Refund", "Supervisor"],
    steps: [
      { agents: ["Supervisor"], text: "Supervisor receives the customer message." },
      { agents: ["Supervisor", "Refund"], text: "Supervisor selects Refund because the refund keyword takes priority." },
      { agents: ["Refund", "Order"], text: "Refund → Order: look up the status of ORD003.", dependency: true },
      { agents: ["Order", "Refund"], text: "Order → Refund: the mock record shows Delivered.", dependency: true },
      { agents: ["Refund"], text: "Refund applies the preliminary eligibility rules." },
      { agents: ["Refund", "Supervisor"], text: "Supervisor returns the preliminary guidance." },
    ],
    response: "Your order may be eligible for a refund, subject to the 7-day refund policy.",
    note: "Preliminary eligibility guidance only. No refund is completed.",
  },
  product: {
    message: "Is the mechanical keyboard in stock?",
    route: ["Supervisor", "Product"],
    steps: [
      { agents: ["Supervisor"], text: "Supervisor receives the customer message." },
      { agents: ["Supervisor", "Product"], text: "Supervisor selects Product using the keyboard keyword." },
      { agents: ["Product"], text: "Product reads the mock catalog: Mechanical Keyboard, RM150, 20 in stock." },
      { agents: ["Product", "Supervisor"], text: "Supervisor returns the mock catalog details." },
    ],
    response: "The demo catalog lists the Mechanical Keyboard at RM150, with 20 in stock.",
  },
};
