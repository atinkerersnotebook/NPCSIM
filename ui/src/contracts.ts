import { z } from "zod";

const record = z.record(z.string(), z.unknown());
export const secondaryConditionSchema = z.strictObject({
  kind: z.enum(["discovered", "carrying", "at_location", "item_at", "opened", "unlocked", "read"]),
  target: z.string().min(1), actor_id: z.string().nullable().default(null),
  quantifier: z.enum(["any", "all"]).default("any"), location_id: z.string().nullable().default(null)
});
export const secondaryGoalSpecSchema = z.strictObject({
  title: z.string().min(1), description: z.string().min(1),
  assigned_actor_ids: z.array(z.string()).min(1),
  conditions: z.array(secondaryConditionSchema).min(1)
});
export const secondaryGoalSchema = secondaryGoalSpecSchema.extend({
  status: z.enum(["active", "achieved"]),
  condition_met: z.array(z.boolean()), completed_revision: z.string().nullable()
});
const gripsSchema = z.array(z.enum(["hand", "paw", "claw", "mouth", "beak"]));
const bodySizeSchema = z.enum(["small", "medium", "large"]);
const embodimentFields = {
  size: bodySizeSchema.default("medium"),
  grips: gripsSchema.default(["hand"]),
  max_held_items: z.number().int().nonnegative().nullable().default(null)
};
const bodySchema = z.strictObject({
  description: z.string(), capabilities: z.array(z.string()), capacity: z.number().int().nonnegative(),
  ...embodimentFields
});
const documentNames = [
  "IDENTITY.md", "SOUL.md", "AGENTS.md", "USER.md", "MEMORY.md",
  "ALIGNMENT_SYNTHESIS.md", "PROACTIVE_PREFERENCES.md", "README.md"
];
const documentNameSchema = z.string().refine(name => documentNames.includes(name) ||
  /^people\/[A-Za-z0-9_-]+\.md$/.test(name));
const agentDocumentsSchema = z.record(documentNameSchema, z.string()).refine(documents => {
  const names = Object.keys(documents);
  return new Set(names.map(name => name.toLowerCase())).size === names.length &&
    names.every(name => name.toLowerCase() !== "people/index.md" || name === "people/INDEX.md");
}, { message: "Document names must be distinct; use people/INDEX.md for the relationship index." });
export const agentProfileSchema = z.strictObject({
  schema_version: z.literal("1.0"), id: z.string().regex(/^[A-Za-z0-9_-]+$/),
  name: z.string().min(1), identity: z.string().min(1), personality: z.string().min(1),
  operating_rules: z.array(z.string()).min(1), constraints: z.array(z.string()).min(1),
  body: bodySchema, scenario_bodies: z.record(z.string(), bodySchema),
  documents: agentDocumentsSchema.default({})
});
export const agentsSchema = z.object({ agents: z.array(agentProfileSchema) });
export type AgentProfile = z.infer<typeof agentProfileSchema>;
export const skillModeSchema = z.enum(["scenario", "npc_only"]);
export type SkillMode = z.infer<typeof skillModeSchema>;
export const turnModeSchema = z.enum(["round_robin", "shared_round"]);
export type TurnMode = z.infer<typeof turnModeSchema>;
export const decisionModeSchema = z.enum(["hybrid", "deterministic", "llm"]);
export type DecisionMode = z.infer<typeof decisionModeSchema>;
export const decisionPolicySchema = z.enum(["directed", "agency", "strict_agency"]);
export type DecisionPolicy = z.infer<typeof decisionPolicySchema>;
export const agencyConfigSchema = z.strictObject({
  temperature: z.number().min(0).max(2),
  seed: z.number().int().min(0).max(4294967294),
  token_budget: z.number().int().positive().default(60000),
  shortlist_min: z.number().int().min(1).max(20),
  shortlist_max: z.number().int().min(1).max(20),
  notebook_lines: z.number().int().min(1).max(50),
  plan_steps_max: z.number().int().min(0).max(5),
  max_vetoes_per_turn: z.number().int().min(0).max(10),
  semantic_candidate_tags: z.boolean().default(true),
  destructive_action_confirmation: z.boolean().default(true),
  protect_required_items: z.boolean().default(true),
  max_safety_confirmations: z.number().int().min(0).max(3).default(1),
  prompt_guardrails: z.boolean().default(true),
  notebook_updates: z.boolean().default(true),
  plan_steps: z.boolean().default(true),
  route_intents: z.boolean().default(true),
  action_reflection: z.boolean().default(true),
  record_solver_choice: z.boolean(),
  scenario_recoveries: z.boolean()
}).refine(value => value.shortlist_min <= value.shortlist_max, {
  message: "Agency shortlist minimum cannot exceed its maximum."
});
export type AgencyConfig = z.infer<typeof agencyConfigSchema>;
const localInferenceSchema = z.object({
  enabled: z.boolean(), executable: z.string(), model_path_environment: z.string(),
  model_path: z.string().nullable().default(null), lora_path: z.string().nullable().default(null),
  global_lora_path: z.string().nullable().default(null),
  scenario_lora_paths: z.record(z.string(), z.string()).default({}),
  lora_path_environment: z.string().nullable(), model_alias: z.string(),
  port_start: z.number(), startup_timeout_seconds: z.number()
});
const externalAgentSchema = z.object({
  schema_version: z.literal("0.1"), service_url: z.string(),
  service_token_environment: z.string().nullable(), llm: z.object({
    base_url: z.string(), decision_model: z.string().nullable().default(null)
  }).passthrough(), local_inference: localInferenceSchema.nullable().default(null),
  health_timeout_seconds: z.number(), lease_timeout_seconds: z.number(),
  max_model_retries: z.number().int().nonnegative()
});
export const dungeonMasterConfigSchema = z.strictObject({
  schema_version: z.literal("1.0"), enabled: z.boolean(), name: z.string().min(1),
  agent: externalAgentSchema.nullable().default(null),
  identity: z.string(), personality: z.string(),
  review_cadence: z.enum(["rounds", "events"]).default("rounds"),
  review_interval_rounds: z.number().int().min(1).max(100).default(1),
  action_narration: z.enum(["all", "changed", "milestones", "off"]).default("all"),
  cache_action_narration: z.boolean().default(true),
  narration_model: z.string().min(1).nullable().default(null),
  highlight_current_evidence: z.boolean().default(false),
  capabilities: z.array(z.enum(["observe_team", "adjudicate_actions", "review_progress", "declare_defeat", "configure_village"])),
  operating_rules: z.array(z.string()).min(1), constraints: z.array(z.string()).min(1)
}).refine(value => !value.capabilities.includes("review_progress") || value.capabilities.includes("observe_team"),
  { message: "Progress reviews require observe_team capability" });
export const dungeonMasterRulingSchema = z.object({
  name: z.string(), scope: z.enum(["action", "episode"]),
  verdict: z.enum(["allowed", "rejected", "continue", "defeat"]),
  reason: z.string(), evidence_ids: z.array(z.string()), source: z.enum(["world", "validation", "ai"]),
  findings: z.array(z.object({ reason: z.string(), evidence_ids: z.array(z.string()) })).optional(),
  model: z.string().nullable().optional(), compression: z.record(z.string(), z.unknown()).nullable().optional(),
  contextual_description: z.string().optional()
});
export type DungeonMasterConfig = z.infer<typeof dungeonMasterConfigSchema>;
export const clockSchema = z.object({
  seconds: z.number().finite().nonnegative(), real_seconds: z.number().finite().nonnegative(),
  rate: z.number().finite().min(1).max(600), running: z.boolean(),
  mode: z.enum(["decision_paused", "continuous"]).default("continuous")
});
export const breadBatchSchema = z.object({
  ingredients: z.array(z.string()),
  stage: z.enum(["measuring", "mixing", "mixed", "rising", "risen", "proofing", "proofed",
    "baking", "baked", "cooling", "cooled", "served", "ruined"]),
  equipment: z.string().nullable(), ready_at: z.number().nullable(),
  deadline: z.number().nullable(), failure: z.string().nullable()
});
export const nutritionSchema = z.object({
  serving_grams: z.number().finite().nonnegative(), calories_kcal: z.number().finite().nonnegative(),
  protein_g: z.number().finite().nonnegative(), carbohydrates_g: z.number().finite().nonnegative(),
  fat_g: z.number().finite().nonnegative(), fiber_g: z.number().finite().nonnegative(),
  sugar_g: z.number().finite().nonnegative()
});
export type Nutrition = z.infer<typeof nutritionSchema>;
export const completionAnalysisSchema = z.object({
  status: z.enum(["pending", "running", "completed", "error"]),
  verdict: z.enum(["pass", "fail"]).nullable(),
  findings: z.array(z.object({ reason: z.string(), evidence_ids: z.array(z.string()) })),
  story: z.array(z.object({ id: z.string(), text: z.string() })),
  final_verification: record.nullable(), story_review: record.nullable(),
  model: z.string().nullable(), model_calls: z.number(), elapsed_seconds: z.number(),
  completed_at: z.string().nullable(), error: z.string().nullable()
});
export type CompletionAnalysis = z.infer<typeof completionAnalysisSchema>;
const needSchema = z.object({
  id: z.string(), enabled: z.boolean(), level: z.number(),
  scale: z.object({ min: z.number(), max: z.number(), higher_means: z.string() }),
  effects: z.array(z.string())
});
const villageEventSchema = z.object({
  minute: z.number().int().nonnegative(), actor: z.string(), action: z.string(),
  target: z.string(), result: z.string(), witnesses: z.array(z.string()),
  details: z.record(z.string(), z.unknown()).optional()
});
const villageMaintenanceSchema = z.object({
  id: z.string(), title: z.string(), assignee: z.string(), location: z.string(),
  day: z.number().int().positive(), release_at: z.number().int().nonnegative(),
  due_at: z.number().int().nonnegative(), worked_minutes: z.number().int().nonnegative(),
  required_minutes: z.number().int().positive(),
  supplies: z.record(z.string(), z.number().int().positive()),
  status: z.enum(["upcoming", "pending", "in_progress", "overdue", "blocked", "completed"]),
  completed_at: z.number().int().nonnegative().nullable().optional(),
  blocker: z.string().nullable().optional()
});
export const villageResearchSchema = z.object({
  id: z.string(), title: z.string(), description: z.string(), owner: z.string(), location: z.string(),
  product: z.string(), kind: z.enum(["food", "crop", "material", "tool"]),
  inputs: z.record(z.string(), z.number().int()), equipment: z.array(z.string()),
  duration: z.number().int(), worked_minutes: z.number().int(), required_minutes: z.number().int(),
  attempts: z.number().int(), successes: z.number().int(), required_successes: z.number().int(),
  discovered_at: z.number().int().nullable(),
  status: z.enum(["researching", "in_progress", "blocked", "discovered"]),
  blocker: z.string().nullable()
});
export type VillageResearchView = z.infer<typeof villageResearchSchema>;
const villageTaskSchema = z.object({
  kind: z.enum(["fetch_shovel", "dig_well", "repair_mill"]),
  assignee: z.string(), status: z.enum(["accepted", "in_progress", "blocked", "completed", "cancelled"]),
  step: z.string(), blocker: z.string().nullable()
});
const villageBeliefSchema = z.object({
  subject: z.string(), location: z.string().nullable(), source: z.string(),
  learned_at: z.number().int().nonnegative(), confidence: z.number().min(0).max(1)
});
const villageRoutineSchema = z.object({ minute: z.number().int(), location: z.string(), activity: z.string() });
const villageJobSchema = z.object({
  location: z.string(), interval: z.number().int().positive(),
  inputs: z.record(z.string(), z.number().int().positive()).default({}),
  outputs: z.record(z.string(), z.number().int().positive()).default({}), equipment: z.string().nullable().default(null),
  duration: z.number().int().positive().default(5), interruptible: z.boolean().default(true),
  batch_size: z.number().int().min(1).max(6).default(1)
});
const villageDeliverySchema = z.object({
  source: z.string(), destination: z.string(), resource: z.string(), seller: z.string(),
  buyer: z.string(), price: z.number().int().positive()
});
const villageResidentSchema = z.object({
  occupation: z.string(), personality: z.string(), skills: z.array(z.string()),
  home: z.string(), work: z.string(), schedule: z.array(villageRoutineSchema),
  job: villageJobSchema.nullable().default(null),
  wake_minute: z.number().int().default(480), bed_minute: z.number().int().default(1320)
});
const villageLifeSchema = z.object({
  hungry: z.boolean(), missed_meals: z.number().int().nonnegative(),
  meals: z.record(z.string(), z.object({
    kind: z.enum(["daily", "breakfast", "daytime"]), due: z.number().int().nonnegative(),
    status: z.enum(["pending", "eaten", "missed"]), source: z.string().nullable()
  })),
  sleeping: z.boolean(), sleep_until: z.number().int().nonnegative().nullable(), last_woke: z.number().int(),
  work: z.object({
    location: z.string(), finishes_at: z.number().int().nonnegative(),
    outputs: z.record(z.string(), z.number().int().positive()), equipment: z.string().nullable(),
    public_work: z.string().nullable().optional(),
    public_inputs: z.record(z.string(), z.number().int().positive()).optional(),
    kind: z.enum(["production", "wagon_repair", "public_craft", "public_work"]).default("production")
  }).nullable(),
  fatigue_days: z.array(z.number().int()).optional(), tea_day: z.number().int().optional(),
  urgent_project: z.string().nullable().optional(), urgent_until: z.number().int().nullable().optional()
});
export type VillageLife = z.infer<typeof villageLifeSchema>;
const villageLotSchema = z.object({
  quantity: z.number().int().positive(), produced_at: z.number().int().nonnegative(),
  expires_at: z.number().int().nonnegative().nullable(),
  ingredients: z.array(z.string()).optional(), source_resource: z.string().nullable().optional()
});
const villageShipmentSchema = z.object({
  resource: z.string(), quantity: z.number().int().positive(), seller: z.string(), buyer: z.string(),
  destination: z.string(), price: z.number().int().positive(), lots: z.array(villageLotSchema).optional()
});
const villageDeadlineSchema = z.object({
  due: z.number().int().nonnegative(), completed_at: z.number().int().nonnegative().nullable(), overdue: z.boolean()
});
const villageWagonSchema = z.object({
  repaired: z.boolean(), driver: z.string().nullable(), automatic: z.boolean(),
  loads: z.array(villageShipmentSchema), route_index: z.number().int(), phase: z.enum(["travel", "unload", "load"]),
  next_event_at: z.number().int(), blocker: z.string().nullable(), hitched: z.boolean().optional()
});
const communicationAppointmentSchema = z.object({
  id: z.string(), version: z.number().int().positive(), project: z.string(),
  members: z.array(z.string()), accepted: z.array(z.string()), place: z.string(),
  due_at: z.number().int().nonnegative(), end_at: z.number().int().nonnegative(), status: z.string()
});
export const communicationSchema = z.object({
  enabled: z.boolean(), scope: z.string(), policy: z.string(),
  network: z.object({ name: z.string(), hub: z.string(), stations: z.array(z.string()),
    lines: z.number().int().nonnegative() }).nullable().optional(),
  notices: z.array(z.object({
    id: z.string(), version: z.number().int().positive(), author: z.string(),
    recipients: z.array(z.string()), recipient_ids: z.array(z.string()).optional(),
    subject: z.string(), description: z.string(),
    type: z.string(), status: z.string(), quantity: z.number().int().positive().nullable(),
    unit_price: z.number().int().positive().nullable().default(null),
    delivery_fee: z.number().int().nonnegative().nullable().default(null),
    destination: z.string().nullable(), destination_id: z.string().nullable().optional(),
    due_at: z.number().int().nonnegative().nullable(),
    updated_at: z.number().int().nonnegative(), private: z.boolean(), response: z.string().nullable(),
    source: z.string(), learned_at: z.number().int().nonnegative().nullable(),
    last_verified_at: z.number().int().nonnegative().nullable().default(null),
    confidence: z.string().nullable(), hops: z.number().int().nonnegative(), source_chain: z.array(z.string()),
    freshness: z.string(), appointment: communicationAppointmentSchema.nullable(),
    commitment: z.object({ status: z.string().nullable(), delivered: z.number().int().nonnegative(),
      paid: z.number().int().nonnegative(), supplier: z.string(), buyer: z.string() }).nullable()
  })),
  boxes: z.array(z.object({ id: z.string(), owner: z.string(), place: z.string(),
    here: z.boolean(), can_read: z.boolean(), notes: z.number().int().nonnegative().nullable().optional() })),
  share_candidates: z.array(z.object({
    listener: z.string(), listener_name: z.string(), candidates: z.array(z.object({
      notice_id: z.string(), known_version: z.number().int().positive(), subject: z.string(),
      learned_at: z.number().int().nonnegative(), freshness: z.string()
    }))
  })),
  contacts: z.array(z.unknown()).default([]),
  fanout: z.record(z.string(), z.unknown()).default({})
});
export type VillageCommunication = z.infer<typeof communicationSchema>;
export const villageFirewoodSchema = z.object({
  enabled: z.boolean(), season: z.enum(["spring", "summer", "autumn", "winter"]), supplier: z.string(),
  firewood_per_log: z.number().int().positive(), split_minutes: z.number().int().positive(),
  sites: z.array(z.object({
    location: z.string(), buyer: z.string(), stock: z.number().int().nonnegative(),
    reserve: z.number().int().nonnegative(), consumed: z.number().int().nonnegative()
  })),
  households: z.array(z.object({
    id: z.string(), location: z.string(), members: z.array(z.string()), occupied: z.boolean(),
    status: z.enum(["warm", "cold", "unoccupied", "not_needed"]), warm_until: z.number().int().nonnegative()
  })),
  policy: z.string()
});
export const villageObservationSchema = z.object({
  warehouse: z.object({
    cart: z.string(), cart_location: z.string().nullable(), cart_driver: z.string().nullable(),
    cart_capacity: z.number().int().positive(), cart_load: z.number().int().nonnegative(),
    loads: z.array(z.object({ task_id: z.string(), product: z.string(), quantity: z.number().int().positive(),
      source: z.string(), destination: z.string() }).passthrough()),
    tasks: z.array(z.object({ id: z.string(), kind: z.enum(["pick", "putaway"]), product: z.string(),
      quantity: z.number().int().positive(), moved: z.number().int().nonnegative(), source: z.string(), destination: z.string() })),
    stock_rules: z.record(z.string(), z.record(z.string(), z.object({
      minimum: z.number().int().nonnegative(), maximum: z.number().int().positive(), quantity: z.number().int().nonnegative()
    })))
  }).optional(),
  legacy: z.object({
    family: z.object({ history: z.string(), inherited_skill: z.string(), obligation: z.string(),
      successor: z.string().nullable().optional() }),
    chronicle: z.array(z.object({ minute: z.number(), kind: z.string(), text: z.string() }).passthrough()),
    lessons: z.array(z.object({ minute: z.number(), kind: z.string(), text: z.string(),
      source: z.string(), learned_at: z.number() }).passthrough()).default([]),
    lineage: z.array(z.string()).default([]), current: z.string().nullable().optional(),
    inherited_coins: z.number().default(0), newcomers_here: z.array(z.string())
  }).optional(),
  firewood: villageFirewoodSchema.optional(),
  communication: communicationSchema.optional(),
  livestock: z.object({
    enabled: z.boolean(), keeper: z.string(), hen_count: z.number().int().positive(),
    bucket_water: z.number().int().nonnegative(), policy: z.string(),
    cow: z.object({ day: z.number().int(), fed: z.boolean(), watered: z.boolean(), cleaned: z.boolean(),
      progress: z.number().int().nonnegative(), eggs: z.number().int().nonnegative(), milk_sessions: z.array(z.string()) }),
    hens: z.object({ day: z.number().int(), fed: z.boolean(), watered: z.boolean(), cleaned: z.boolean(),
      progress: z.number().int().nonnegative(), eggs: z.number().int().nonnegative(), milk_sessions: z.array(z.string()) })
  }).optional(),
  research: z.object({
    enabled: z.boolean(), projects: z.array(villageResearchSchema), policy: z.string()
  }).optional(),
  maintenance: z.object({
    enabled: z.boolean(), jobs: z.array(villageMaintenanceSchema), policy: z.string()
  }).optional(),
  equipment: z.object({
    enabled: z.boolean(), policy: z.string(), assets: z.array(z.object({
      id: z.string(), entity: z.string(), location: z.string(), category: z.string(),
      communal: z.boolean(), owner: z.string().nullable(), tier: z.number().int().nonnegative(),
      tier_name: z.string(), duration_factor: z.number(), batch_size: z.number().int().positive(),
      capacity: z.number().int().nonnegative(), fuel_factor: z.number(), next_tier: z.string().nullable(),
      upgrade_cost: z.number().int().nonnegative().nullable(), upgrade_supplies: z.record(z.string(), z.number().int()),
      upgrade_finishes_at: z.number().int().nonnegative().nullable()
    }))
  }).optional(),
  minute: z.number().int().nonnegative(), day: z.number().int().positive(), time: z.string(),
  residents: z.array(z.object({
    id: z.string(), name: z.string(), occupation: z.string(), activity: z.string()
  })),
  stocks: z.record(z.string(), z.number().int().nonnegative()),
  coins: z.number().int().nonnegative(),
  resource_inventory: z.record(z.string(), z.number().int().nonnegative()),
  tasks: z.array(villageTaskSchema.extend({ id: z.string() })),
  events: z.array(villageEventSchema), policy: z.string(),
  notices: z.array(villageEventSchema).optional(),
  wagon: villageWagonSchema.extend({ location: z.string().nullable() }).nullable().optional(),
  personal: z.object({
    occupation: z.string(), personality: z.string(), skills: z.array(z.string()),
    beliefs: z.record(z.string(), villageBeliefSchema),
    relationships: z.record(z.string(), z.number().int()),
    schedule: z.array(villageRoutineSchema), routine: villageRoutineSchema,
    job: villageJobSchema.nullable(), next_work: z.number(), busy_until: z.number(),
    available_at: z.number().int().optional(), known_routes: z.array(z.string()).optional(),
    routes: z.array(z.object({destination: z.string(), path: z.array(z.string()), steps: z.number().int()})).optional(),
    stock_report: z.record(z.string(), z.record(z.string(), z.number().int().nonnegative())).optional(),
    stock_report_at: z.number().int().nullable().optional(), shipments: z.array(villageShipmentSchema).optional(),
    timber_route: z.boolean().optional(), horse_location: z.string().nullable().optional(),
    horse_fed_today: z.boolean().nullable().optional(), deadlines: z.record(z.string(), villageDeadlineSchema).optional(),
    deliveries: z.array(villageDeliverySchema), active_delivery: z.number().int().nullable(),
    life: villageLifeSchema.extend({
      rest_due: z.boolean(), wake_minute: z.number().int(), bed_minute: z.number().int(), home: z.string(), tavern: z.string(),
      cooldown_factor: z.number().int().min(1).max(4).optional(),
      breakfast: z.boolean().optional(), breakfast_delay: z.number().int().optional()
    }).optional()
  }).passthrough().optional()
}).passthrough();
export type VillageObservation = z.infer<typeof villageObservationSchema>;
const villageActivityViewSchema = z.object({
  actor: z.string(), label: z.string(), location: z.string(), start: z.number().int().nonnegative(),
  end: z.number().int().nonnegative(), status: z.string()
});
const villageDayPolicySchema = z.object({
  breakfast: z.boolean(), breakfast_delay: z.number().int(), meal_window: z.number().int(),
  event_driven_waits: z.boolean(), require_tea_use: z.boolean(),
  anti_idle: z.boolean().default(false), purposeful_downtime: z.boolean().default(false), idle_review_minutes: z.number().int().min(15).max(240).default(60),
  require_manure_use: z.boolean().default(true), demand_led_completion: z.boolean().default(false),
  typed_execution: z.boolean().default(false)
});
const villageDashboardSchema = z.object({
  firewood: villageFirewoodSchema.nullable().optional(),
  communication: communicationSchema.nullable().optional(),
  research: z.array(villageResearchSchema).optional(),
  maintenance: z.array(villageMaintenanceSchema).optional(),
  equipment: z.array(z.object({
    id: z.string(), entity: z.string(), location: z.string(), category: z.string(), communal: z.boolean(),
    owner: z.string().nullable(), tier: z.number().int().nonnegative(), tier_name: z.string(),
    duration_factor: z.number(), batch_size: z.number().int().positive(), capacity: z.number().int().nonnegative(),
    fuel_factor: z.number(), upgrade_worker: z.string().nullable(), upgrade_finishes_at: z.number().int().nonnegative().nullable()
  })).optional(),
  orders: z.array(z.object({
    id: z.string(), buyer: z.string(), seller: z.string(), product: z.string(),
    quantity: z.number().int().nonnegative(), delivered: z.number().int().nonnegative(),
    status: z.string(), deadline: z.number().int().nonnegative(),
    source: z.string().optional(), destination: z.string().optional(),
    production_plan: z.record(z.string(), z.number().int()).optional(), reason: z.string().nullable().optional()
  })).default([]),
  products: z.array(z.object({
    location: z.string(), product: z.string(), quantity: z.number().int().nonnegative(),
    usable: z.number().int().nonnegative(), expiring: z.number().int().nonnegative(),
    reserve: z.number().int().nonnegative()
  })).default([]),
  accounts: z.array(z.object({
    owner: z.string(), sales: z.number().int().nonnegative(), purchases: z.number().int().nonnegative(),
    fees: z.number().int(), subsidies: z.number().int(), net_cash: z.number().int(),
    inventory_value: z.number().int().nonnegative()
  })).default([]),
  activities: z.array(villageActivityViewSchema).default([]),
  projects: z.array(z.object({
    id: z.string(), owner: z.string(), title: z.string(), progress: z.number().int().nonnegative(),
    required: z.number().int().nonnegative(), status: z.string()
  })).default([]),
  public_works: z.array(z.object({
    id: z.string(), title: z.string(), location: z.string(), status: z.string(),
    materials: z.record(z.string(), z.number().int().nonnegative()),
    progress: z.record(z.string(), z.number().int().nonnegative()),
    due: z.number().int().nonnegative().nullable(), workers: z.array(z.string())
  })).default([]),
  quests: z.array(z.object({
    id: z.string(), actor: z.string(), title: z.string(), progress: z.number().int().nonnegative(),
    required: z.number().int().nonnegative(), status: z.string()
  })).default([]),
  visitors: z.array(z.object({
    id: z.string(), name: z.string(), location: z.string(), arrival: z.number().int().nonnegative(),
    departure: z.number().int().nonnegative().nullable(), status: z.string(),
    stock: z.record(z.string(), z.number().int().nonnegative()).optional(),
    coins: z.number().int().nonnegative().optional(),
    activities: z.array(villageActivityViewSchema).default([])
  })).default([]),
  trades: z.array(z.object({
    id: z.string(), visitor: z.string(), resident: z.string(),
    direction: z.enum(["export", "import", "order", "meal", "lodging"]),
    resource: z.string(), quantity: z.number().int().positive(), payment: z.number().int().nonnegative(),
    minute: z.number().int().nonnegative(), location: z.string(), source: z.string()
  })).default([]),
  incidents: z.array(z.object({
    id: z.string(), title: z.string(), location: z.string(), start: z.number().int().nonnegative(),
    end: z.number().int().nonnegative(), status: z.string()
  })).default([]),
  time_use: z.record(z.string(), z.object({
    since: z.number().int().nonnegative(), sleep: z.number().int().nonnegative(),
    work: z.number().int().nonnegative(), travel: z.number().int().nonnegative(),
    wait: z.number().int().nonnegative(), leisure: z.number().int().nonnegative(),
    idle: z.number().int().nonnegative(), successful_actions: z.number().int().nonnegative()
  })).default({}),
  day_policy: villageDayPolicySchema.nullable().optional()
});
const villageStateSchema = z.object({
  communication: z.object({}).nullable().optional(),
  economy: z.object({ config: z.object({
    suppliers: z.record(z.string(), z.string()),
    supplier_alternatives: z.record(z.string(), z.array(z.string())).default({})
  }).nullable().optional() }).nullable().optional(),
  legacy: z.object({
    chronicle: z.array(z.object({ minute: z.number(), kind: z.string(), text: z.string(),
      source_event: z.number().nullable().optional(), lesson: z.string().nullable().optional(),
      origin_world_id: z.string().nullable().optional(), origin_minute: z.number().nullable().optional() })),
    newcomers: z.record(z.string(), z.object({ day: z.number(), name: z.string(), home: z.string(),
      reason: z.string(), departure_day: z.number().nullable() })),
    recorded_events: z.number(), last_day: z.number(), learned: z.record(z.string(), z.array(z.number())),
    lessons: z.record(z.string(), z.array(z.object({ entry: z.number(), learned_at: z.number(), source: z.string() }))).optional(),
    lineage: z.record(z.string(), z.array(z.string())).optional(),
    current: z.record(z.string(), z.string()).optional(),
    inherited_coins: z.record(z.string(), z.number()).optional(),
    handoff: z.record(z.string(), z.string()).nullable().optional()
  }).nullable().optional(),
  minute: z.number().int().nonnegative(),
  residents: z.record(z.string(), z.object({
    beliefs: z.record(z.string(), villageBeliefSchema),
    memories: z.array(z.number().int().nonnegative()), trust: z.record(z.string(), z.number().int()),
    activity: z.string(), next_work: z.number(), busy_until: z.number(),
    cargo: z.record(z.string(), z.number().int().nonnegative()),
    delivery: z.number().int().nullable(), delivery_cursor: z.number().int(),
    last_news_day: z.number().int().default(-1), life: villageLifeSchema.nullable().default(null),
    available_at: z.number().int().optional(), known_routes: z.array(z.string()).optional(),
    shipments: z.array(villageShipmentSchema).optional(), timber_route: z.boolean().optional(),
    fertilized_harvests: z.number().int().nonnegative().optional()
  })),
  stocks: z.record(z.string(), z.record(z.string(), z.number().int().nonnegative())),
  coins: z.record(z.string(), z.number().int().nonnegative()),
  tasks: z.record(z.string(), villageTaskSchema.extend({
    requester: z.string(), rendezvous: z.string(), progress: z.number().int(),
    evidence: z.array(z.number().int().nonnegative())
  })),
  events: z.array(villageEventSchema), breakdown: z.boolean(), repaired: z.boolean(),
  dungeon_appeals: z.array(z.object({ id: z.string(), actor: z.string(), request: z.string(),
    category: z.enum(["help", "resource", "event"]), created_at: z.number().int().nonnegative(),
    expires_at: z.number().int().nonnegative(), status: z.enum(["pending", "answered", "declined", "timed_out"]),
    response: z.string().nullable(), npc_acknowledgement: z.string().optional(),
    acknowledgement_expires_at: z.number().int().nonnegative().optional(),
    world_changes: z.array(z.object({ kind: z.string(), location: z.string(), product: z.string(),
      quantity: z.number().int().nonnegative(), inventory_location_note: z.string().nullable().optional() })).optional()
  })).default([]),
  travel_events: z.array(z.object({
    actor: z.string(), origin: z.string(), destination: z.string(), edge: z.string(),
    started_at: z.number().int().nonnegative(), ended_at: z.number().int().nonnegative(),
    status: z.enum(["completed", "cancelled"]), current_location: z.string()
  })).default([]),
  well_dug: z.boolean(), bread_after_repair: z.number().int().nonnegative(),
  roster: z.record(z.string(), villageResidentSchema).default({}),
  role_contributions: z.record(z.string(), z.number().int().nonnegative()).default({}),
  project_contributions: z.record(z.string(), z.record(z.string(), z.number().int().nonnegative())).default({}),
  shovel_recovered: z.boolean().default(false),
  wagon: villageWagonSchema.nullable().default(null), bread_deliveries: z.number().int().nonnegative().default(0),
  notices: z.array(villageEventSchema).default([]),
  dashboard: villageDashboardSchema.nullable().optional(),
  day_policy: villageDayPolicySchema.nullable().optional(),
  horse_leader: z.string().nullable().optional(), horse_fed_day: z.number().int().optional(),
  deadlines: z.record(z.string(), villageDeadlineSchema).optional(),
  stock_lots: z.record(z.string(), z.record(z.string(), z.array(villageLotSchema))).optional(),
  stock_history: z.array(z.object({
    minute: z.number().int().nonnegative(),
    stocks: z.record(z.string(), z.record(z.string(), z.number().int().nonnegative())),
    coins: z.record(z.string(), z.number().int().nonnegative())
  })).optional(),
  warehouse_cart_driver: z.string().nullable().optional(),
  warehouse_task_progress: z.record(z.string(), z.number().int().nonnegative()).optional(),
  warehouse_cart_loads: z.array(z.object({ task_id: z.string(), product: z.string(),
    quantity: z.number().int().positive(), source: z.string(), destination: z.string() }).passthrough()).optional()
});
export const observationSchema = z.object({
  contract_version: z.literal("1.0"), world_id: z.string(), session_id: z.string(),
  observation_revision: z.string(),
  village: villageObservationSchema.optional(),
  bbq: z.object({
    target_f: z.number().finite(), tolerance_f: z.number().finite().positive(),
    duration_seconds: z.number().int().positive(), elapsed_seconds: z.number().int().nonnegative(),
    temperature_f: z.number().finite(), heat_percent: z.number().finite().min(0).max(100),
    in_band_seconds: z.number().int().nonnegative(), in_band_percent: z.number().finite().min(0).max(100),
    minimum_in_band_percent: z.number().finite().positive().max(100), in_band: z.boolean(),
    flare_active: z.boolean(), flare_count: z.number().int().nonnegative(),
    max_deviation_f: z.number().finite().nonnegative(), status: z.enum(["tending", "passed", "failed"]),
    history: z.array(z.object({
      seconds: z.number().int().nonnegative(), temperature_f: z.number().finite(),
      heat_percent: z.number().finite().min(0).max(100)
    }))
  }).optional(),
  erp: z.object({
    prompt: z.string(), command: z.string(), output: z.string(),
    invoice_status: z.enum(["on_hold", "matched", "released"])
  }).optional(),
  clock: clockSchema.nullable().optional(),
  bread_batches: z.record(z.string(), breadBatchSchema).optional(),
  ingredient_stock: z.record(z.string(), z.number().int().nonnegative()).optional(),
  voyage: z.object({
    tide: z.enum(["low", "high"]), turns_until_change: z.number().int().positive(),
    policy: z.string(), seaworthy: z.boolean().optional(), crew_aboard: z.boolean().optional()
  }).optional(),
  self: z.object({
    actor_id: z.string(), location_id: z.string(),
    searched: z.array(z.string()).optional(),
    body: z.object({
      id: z.string(), description: z.string(), capabilities: z.array(z.string()),
      ...embodimentFields,
      carrying: z.object({ rule: z.string(), limit: z.number(), used: z.number() })
    }),
    inventory: z.array(z.object({ id: z.string(), name: z.string(), inventory_units: z.number().int().positive().optional() })),
    needs: z.array(needSchema)
  }),
  location: z.object({ id: z.string(), description: z.string() }),
  narrative: z.string(),
  secondary_goals: z.array(z.object({
    id: z.string(), title: z.string(), description: z.string(), status: z.enum(["active", "achieved"]),
    conditions: z.array(z.string())
  })).optional(),
  role: z.string().optional(),
  visible_actors: z.array(z.object({
    actor_id: z.string(), inventory: z.array(z.object({ id: z.string(), name: z.string() })),
    capabilities: z.array(z.string()).optional()
  })).optional(),
  skill_challenges: z.array(z.object({
    id: z.string(), description: z.string(), target: z.string(), capability: z.string(),
    completed_by: z.string().nullable(), reason: z.string().nullable()
  })).optional(),
  scenario_milestones: z.array(z.object({ id: z.string(), label: z.string() })).optional(),
  messages: z.array(z.object({ actor_id: z.string(), text: z.string() })).optional(),
  opening: z.boolean().optional(),
  discovered_goal: z.object({ objective: z.string().min(1), type: z.string().min(1), source_id: z.string().min(1) }).optional(),
  visible_entities: z.array(z.object({
    id: z.string(), description: z.string(), food: z.boolean().optional(),
    nutrition: nutritionSchema.nullable().optional(),
    carry_grips: gripsSchema.optional(), use_grips: gripsSchema.optional(),
    preparation: z.record(z.string(), z.string()).optional(),
    ingredients: z.array(z.string()).optional(),
    power: z.enum(["off", "on"]).optional(), plugged_into: z.string().nullable().optional(),
    text: z.string().optional(),
    traversal_capabilities: z.array(z.string()).optional(),
    max_body_size: bodySizeSchema.optional(),
    required_work: z.array(z.string()).optional()
  }).passthrough()),
  actions: z.array(z.object({
    id: z.string(), description: z.string(), arguments_schema: record,
    availability: z.enum(["available", "unknown", "blocked"]),
    reason: z.string().nullable().optional(),
    target_requirements: z.record(z.string(), z.string().nullable()).optional()
  }).passthrough())
});
const proxyConfigSchema = z.object({
    base_url: z.string(), model: z.string().nullable(), token_environment: z.string().nullable(),
    text_generation_model: z.string().nullable().default(null),
    decision_model: z.string().nullable().default(null),
    reasoning_model: z.string().nullable().default(null),
    evaluation_model: z.string().nullable().default(null),
    text_generation_message_format: z.enum(["normal", "compact", "shorthand", "fact-shorthand"]).nullable().default(null),
    decision_message_format: z.enum(["normal", "compact", "shorthand", "fact-shorthand"]).nullable().default(null),
    reasoning_message_format: z.enum(["normal", "compact", "shorthand", "fact-shorthand"]).nullable().default(null),
    evaluation_message_format: z.enum(["normal", "compact", "shorthand", "fact-shorthand"]).nullable().default(null),
    text_generation_message_deduplicate: z.boolean().nullable().default(null),
    decision_message_deduplicate: z.boolean().nullable().default(null),
    reasoning_message_deduplicate: z.boolean().nullable().default(null),
    evaluation_message_deduplicate: z.boolean().nullable().default(null),
    text_generation_message_relevant_memory: z.boolean().nullable().default(null),
    decision_message_relevant_memory: z.boolean().nullable().default(null),
    reasoning_message_relevant_memory: z.boolean().nullable().default(null),
    evaluation_message_relevant_memory: z.boolean().nullable().default(null),
    text_generation_message_aggregate_events: z.boolean().nullable().default(null),
    decision_message_aggregate_events: z.boolean().nullable().default(null),
    reasoning_message_aggregate_events: z.boolean().nullable().default(null),
    evaluation_message_aggregate_events: z.boolean().nullable().default(null),
    text_generation_message_perception_delta: z.boolean().nullable().default(null),
    decision_message_perception_delta: z.boolean().nullable().default(null),
    reasoning_message_perception_delta: z.boolean().nullable().default(null),
    evaluation_message_perception_delta: z.boolean().nullable().default(null),
    timeout_seconds: z.number(),
    message_format: z.enum(["normal", "compact", "shorthand", "fact-shorthand"]).default("normal"),
    message_deduplicate: z.boolean().default(false),
    message_relevant_memory: z.boolean().default(false),
    message_aggregate_events: z.boolean().default(false),
    message_perception_delta: z.boolean().default(false),
    action_context_mode: z.enum(["structured", "both", "narrative"]).default("structured"),
    use_memory_tiers: z.boolean().default(false)
});
export const configSchema = z.object({
  schema_version: z.literal("1.0"),
  proxy: proxyConfigSchema,
  stall_planner: z.object({
    llm: proxyConfigSchema,
    scenario_ids: z.array(z.string()).default([]),
    stall_window: z.number().int().min(2).max(12).default(3),
    max_calls: z.number().int().min(1).max(60).default(6),
    max_tokens: z.number().int().min(256).max(8192).default(2048),
    continue_after_progress: z.boolean().default(true)
  }).nullable().default(null),
  world: z.object({
    transport: z.enum(["stdio", "streamable_http"]), scenario: z.string(),
    command: z.string().nullable(), args: z.array(z.string()), url: z.string().nullable()
  }),
  budgets: z.object({
    max_actions: z.number(), max_model_calls: z.number(), max_seconds: z.number(), repetition_window: z.number()
  }),
  local_inference: localInferenceSchema,
  external_agents: z.record(z.string(), externalAgentSchema).default({})
});
export const worldEditProposalSchema = z.object({
  id: z.string(), revision: z.string(), instruction: z.string(), status: z.enum(["pending", "applied"]),
  plan: z.object({
    summary: z.string(),
    additions: z.record(z.string(), z.object({
      name: z.string(), kind: z.string(), description: z.string(),
      location: z.string().nullable().optional(), destination: z.string().nullable().optional(),
      hidden: z.boolean().optional(), discovery_target: z.string().nullable().optional()
    }).passthrough()),
    key_bindings: z.record(z.string(), z.string()),
    secondary_goals: z.record(z.string(), secondaryGoalSpecSchema).default({})
  })
});
export const npcChatSchema = z.object({ question: z.string(), answer: z.string(), private: z.literal(true) });
export const runModeSchema = z.strictObject({
  run_id: z.string().min(1), run_until_complete: z.boolean()
});
export const budgetExtensionSchema = z.strictObject({
  run_id: z.string().min(1),
  add_actions: z.number().int().nonnegative(),
  add_model_calls: z.number().int().nonnegative(),
  add_tokens: z.number().int().nonnegative().default(0),
  add_seconds: z.number().nonnegative()
}).refine(value => value.add_actions > 0 || value.add_model_calls > 0 || value.add_tokens > 0 || value.add_seconds > 0,
  "Add at least one action, model call, token, or minute.");
export const runSchema = z.object({
  schema_version: z.literal("1.0"), id: z.string(), world_id: z.string(),
  session_id: z.string(), actor_id: z.string(), title: z.string(), scenario_id: z.string(),
  status: z.string(), reason: z.string(), created_at: z.string(),
  actions: z.number(), model_calls: z.number(), cycles: z.number(), elapsed_seconds: z.number(),
  run_until_complete: z.boolean().optional(),
  followup_model_calls: z.number().int().nonnegative().optional(),
  previous_review_model_calls: z.number().int().nonnegative().optional(),
  config: configSchema.optional(),
  model: z.string().nullable(),
  observation: observationSchema.nullable().optional(),
  successful: z.boolean().nullable().optional(),
  tokens_used: z.number().int().nonnegative().optional(),
  verification: z.object({status: z.string(), evidence: record.optional()}).passthrough().optional(),
  completion_analysis: completionAnalysisSchema.optional(),
  agent_assignments: z.record(z.string(), z.string()).optional(),
  world_edit_proposals: z.record(z.string(), worldEditProposalSchema).optional(),
  skill_mode: skillModeSchema.optional(),
  turn_mode: turnModeSchema.optional(),
  decision_mode: decisionModeSchema.optional(),
  decision_policy: decisionPolicySchema.optional(),
  agency: agencyConfigSchema.optional(),
  dungeon_master: z.object({
    config: dungeonMasterConfigSchema, model_calls: z.number().int().nonnegative(),
    last_review_action: z.number().int().nonnegative()
  }).optional(),
  agent_profiles: z.record(z.string(), agentProfileSchema).optional(),
  agents: z.record(z.string(), z.object({
    role: z.string(), memory: record, observation: observationSchema.nullable()
  }).passthrough()).optional(),
  goal: z.object({ id: z.string(), objective: z.string(), type: z.string(), status: z.string(),
    revealed: z.boolean().optional() })
}).passthrough();
export const worldSchema = z.object({
  village: villageStateSchema.nullable().optional(),
  secondary_goals: z.record(z.string(), secondaryGoalSchema).default({}),
  world_id: z.string(), revision: z.number(),
  clock: clockSchema.nullable().optional(),
  batches: z.record(z.string(), breadBatchSchema).optional(),
  ingredient_stock: z.record(z.string(), z.number().int().nonnegative()).optional(),
  exit_location: z.string().nullable().optional(),
  entities: z.record(z.string(), z.object({
    name: z.string(), kind: z.string(), description: z.string(),
    location: z.string().nullable().optional(), open: z.boolean().nullable().optional(),
    traversal_capabilities: z.array(z.string()).optional(),
    max_body_size: bodySizeSchema.nullable().optional(),
    required_challenges: z.array(z.string()).optional(),
    locked: z.boolean().nullable().optional(), takable: z.boolean().optional(),
    inventory_units: z.number().int().positive().optional(),
    carry_grips: gripsSchema.optional(), use_grips: gripsSchema.optional(),
    food: z.boolean().optional(), nutrition: nutritionSchema.nullable().optional(),
    readable_text: z.string().nullable().optional(), preparation: z.record(z.string(), z.string()).optional(),
    ingredients: z.array(z.string()).optional(),
    power: z.enum(["off", "on"]).nullable().optional(), plugged_into: z.string().nullable().optional(),
    damage: z.number().optional(), health: z.number().nullable().optional(), max_health: z.number().nullable().optional(),
    destination: z.string().nullable().optional(), lock_id: z.string().nullable().optional(), jammed: z.boolean().optional()
  }).passthrough()),
  actors: z.record(z.string(), z.object({
    actor_id: z.string(), location_id: z.string(), start_location_id: z.string(), inventory: z.array(z.string()),
    visited_locations: z.array(z.string()).optional(),
    inspected: z.array(z.string()).optional(), examined: z.array(z.string()).optional(),
    searched_states: z.record(z.string(), z.string()).optional(),
    read_entities: z.array(z.string()).optional(),
    body: z.object({ description: z.string(), capabilities: z.array(z.string()), capacity: z.number(), ...embodimentFields }),
    needs: z.record(z.string(), z.object({
      enabled: z.boolean(), level: z.number(), rate: z.number(), threshold: z.number()
    }))
  }).passthrough())
}).passthrough();
export const stateSchema = z.object({
  run: runSchema.nullable(), observation: observationSchema.nullable(),
  world: worldSchema.nullable(), memory: record,
  in_flight: z.boolean(), event_count: z.number(), config: configSchema
});
export const eventSchema = z.object({
  id: z.string(), sequence: z.number(), run_id: z.string(), session_id: z.string(),
  actor_id: z.string(), kind: z.string(), cycle: z.number(), timestamp: z.string(),
  round: z.number().int().positive().nullable().optional(),
  round_action_index: z.number().int().nonnegative().optional(),
  village_minute: z.number().int().nonnegative().optional(), actor_name: z.string().optional(),
  free_action: z.boolean().optional(),
  payload: z.unknown()
});
export const eventsSchema = z.object({ run_id: z.string().nullable(), events: z.array(eventSchema) });
export const reportFormatSchema = z.enum([
  "narrative", "sitrep", "bluf", "brevity", "metar", "salute",
  "telegraphic", "headline", "sbar", "logfmt", "adr", "rfc2119"
]);
export const recordedStorySchema = z.object({
  run_id: z.string(), cursor: z.number(), total_events: z.number(), days: z.array(z.number()),
  backfilling: z.boolean(), error: z.string().nullable(), next: z.number().nullable(),
  format: reportFormatSchema.default("narrative"),
  paragraphs: z.array(z.object({ sequence: z.number(), id: z.string(), actor_id: z.string(),
    day: z.number().nullable(), text: z.string(), version: z.number() }))
});
export type RecordedStory = z.infer<typeof recordedStorySchema>;
export const modelsSchema = z.object({ models: z.array(z.string()) });
export const scenariosSchema = z.object({ scenarios: z.array(z.object({
  id: z.string(), title: z.string(), objective: z.string(), public_details: z.string(),
  has_private_details: z.boolean(),
  agent_slots: z.array(z.object({ id: z.string(), profile_id: z.string(), start_location: z.string() }))
})) });
export const historySchema = z.object({ runs: z.array(runSchema) });
export const historyDetailSchema = z.object({ run: runSchema, events: z.array(eventSchema) });
const benchmarkAttemptSchema = z.object({
  run_id: z.string(), scenario_id: z.string(), status: z.string(),
  outcome: z.enum(["pass", "fail", "incomplete", "review", "unknown"]),
  actions: z.number().nonnegative(), model_calls: z.number().nonnegative(),
  general_llm_calls: z.number().nonnegative().default(0),
  general_llm_avg_seconds: z.number().nonnegative().nullable().default(null),
  reasoning_llm_calls: z.number().nonnegative().default(0),
  reasoning_llm_avg_seconds: z.number().nonnegative().nullable().default(null),
  elapsed_seconds: z.number().nonnegative(), created_at: z.string().nullable().optional(),
  verdict: z.string().nullable().optional(), verification_status: z.string().nullable().optional(),
  successful: z.boolean().nullable().optional(), reason: z.string(), source: z.string()
  , decision_policy: z.string().default("directed"), tokens_used: z.number().nonnegative().default(0),
  agency_metrics: z.record(z.string(), z.unknown()).nullable().default(null),
  agency_result: z.record(z.string(), z.unknown()).nullable().default(null)
});
export const benchmarkOverviewSchema = z.object({
  scenarios: z.array(z.object({
    number: z.number().int().positive(), scenario_id: z.string(), grade: z.string(),
    gate: z.string(), description: z.string(), builds_on: z.array(z.number()), attempt_count: z.number().nonnegative(),
    stats: z.object({
      npcs: z.number().nonnegative(), playable: z.number().nonnegative(),
      locations: z.number().nonnegative(), items: z.number().nonnegative(),
      doors: z.number().nonnegative(), containers: z.number().nonnegative(),
      recipes: z.number().nonnegative(), entities: z.number().nonnegative()
    }),
    status: z.enum(["pass", "fail", "incomplete", "review", "unknown", "not_run"]),
    latest: benchmarkAttemptSchema.nullable()
  })),
  warnings: z.array(z.string()),
  kpis: z.object({
    total: z.number().nonnegative(), passed: z.number().nonnegative(),
    failed: z.number().nonnegative(), incomplete: z.number().nonnegative(),
    not_run: z.number().nonnegative()
  }),
  agency: z.object({
    runs: z.number().nonnegative(),
    successes: z.number().nonnegative(),
    autonomous_runs: z.number().nonnegative(),
    mean_solver_agreement: z.number().nullable(),
    mean_prompt_tokens: z.number().nullable(),
    controller_issued_actions: z.number().nonnegative()
  })
});
export type BenchmarkOverview = z.infer<typeof benchmarkOverviewSchema>;
export const episodeSaveRequestSchema = z.strictObject({
  run_id: z.string().regex(/^[0-9a-f]{32}$/), name: z.string().trim().min(1).max(120)
});
export const episodeLoadRequestSchema = z.strictObject({
  save_id: z.string().regex(/^[0-9a-f]{32}$/),
  current_run_id: z.string().regex(/^[0-9a-f]{32}$/).nullable()
});
export const episodeSaveSummarySchema = z.object({
  id: z.string().regex(/^[0-9a-f]{32}$/), name: z.string(), saved_at: z.string(),
  source_run_id: z.string(), title: z.string(), scenario_id: z.string(), status: z.string(),
  actions: z.number().int().nonnegative(), model_calls: z.number().int().nonnegative(),
  resumable: z.boolean(), village_minute: z.number().int().nonnegative().nullable(),
  simulation_seconds: z.number().nonnegative().nullable(),
  automatic: z.boolean().default(false)
});
export const episodeSavesSchema = z.object({saves: z.array(episodeSaveSummarySchema)});
export const episodeSaveResultSchema = z.object({save: episodeSaveSummarySchema, state: stateSchema});
export type EpisodeSaveSummary = z.infer<typeof episodeSaveSummarySchema>;
export type State = z.infer<typeof stateSchema>;
export type World = z.infer<typeof worldSchema>;
export type RunEvent = z.infer<typeof eventSchema>;
