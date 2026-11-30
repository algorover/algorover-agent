import { CheckCircle2, LockKeyhole, PencilLine, PlugZap, Plus, Save, ShieldCheck, Trash2 } from "lucide-react"
import { type ChangeEvent, type FormEvent, useCallback, useEffect, useState } from "react"
import { credentialVenues, errorMessage, tr } from "../../api/client"
import { callOperation, OperationError } from "../../api/operations"
import { credentialTargetFromHash } from "../../app/routes"
import { isText, oneOf, useRemembered } from "../../app/viewMemory"
import type { CredentialCheck, CredentialField, CredentialVenue } from "../../model/types"
import { Alert, AlertDescription, AlertTitle } from "../../components/ui/alert"
import { Button } from "../../components/ui/button"
import { Empty } from "../../components/Empty"
import { RequiredMark } from "../../components/icons"
import { useConfirm } from "../../components/confirm/useConfirm"
import { Card } from "../../components/ui/card"
import { Input } from "../../components/ui/input"
import { NativeSelect, NativeSelectOption } from "../../components/ui/native-select"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "../../components/ui/tabs"
import styles from "./Credentials.module.scss"
import { CredentialCheckResult } from "./CredentialCheckResult"

const credentialModes = ["demo", "live"] as const
type CredentialMode = (typeof credentialModes)[number]
type CredentialSection = "saved" | "add"

function fieldLabel(venue: string, field: CredentialField): string {
	// An exchange may call a field by its own name (credentials.venueFields.<venue>.<field>).
	return tr(`credentials.venueFields.${venue}.${field.field}`, { defaultValue: tr(`credentials.fields.${field.field}`, { defaultValue: field.label }) })
}
const isPlainCredential = (field: string) => ["account_address", "account_index", "api_key_index", "wallet_address", "subaccount"].includes(field)
const isMultilineCredential = (field: string) => field === "api_secret"

export function Credentials() {
	const confirm = useConfirm()
	const [venues, setVenues] = useState<CredentialVenue[]>([])
	// A link from a deployment or an account names what to configure; the page is mounted anew for each visit.
	// A link names the exchange and mode to configure; otherwise the page opens where the user left it.
	// Only the place is remembered, never what was typed into the form.
	const [linked] = useState(() => credentialTargetFromHash())
	const [venue, setVenue] = useRemembered("credentials.venue", "", isText, linked?.venue)
	const [mode, setMode] = useRemembered<CredentialMode>("credentials.mode", "demo", oneOf("demo", "live"), linked?.mode)
	const [section, setSection] = useRemembered<CredentialSection>("credentials.section", "add", oneOf("add", "saved"),
		linked ? "add" : undefined)
	const [values, setValues] = useState<Record<string, string>>({})
	const [status, setStatus] = useState(tr("credentials.loading"))
	const [savedFieldCount, setSavedFieldCount] = useState<number | null>(null)
	const [deleteError, setDeleteError] = useState("")
	const [deleting, setDeleting] = useState("")
	// Only tests run since entering the page this time are shown, keyed by venue:mode.
	const [latestChecks, setLatestChecks] = useState<Record<string, CredentialCheck>>({})
	const [formCheck, setFormCheck] = useState<CredentialCheck | null>(null)
	// Required fields left empty the last time "Test connection" or "Save and test" was clicked; each is cleared once it is filled in.
	const [missingFields, setMissingFields] = useState<string[]>([])
	const [checking, setChecking] = useState("")
	const [checkError, setCheckError] = useState("")
	// A test asked within the Host's spacing of tests: no verdict, not a failure.
	const [checkTooSoon, setCheckTooSoon] = useState(false)
	const availableVenues = venues.filter((item) => !item.delete_only)
	const selected = availableVenues.find((item) => item.venue === venue)
	const fields = selected?.modes[mode] ?? []
	const savedCredentialGroups = venues.flatMap((item) =>
		credentialModes.flatMap((credentialMode) => {
			const configuredFields = item.modes[credentialMode].filter((field) => field.configured)
			return configuredFields.length
				? [{ venue: item.venue, mode: credentialMode, fields: configuredFields, deleteOnly: item.delete_only }]
				: []
		}),
	)
	const load = useCallback(async () => {
		try {
			const result = credentialVenues((await callOperation<{ credentials: unknown }>("credentials.list")).credentials)
			setVenues(result)
			const available = result.filter((item) => !item.delete_only)
			setVenue((current) => available.find((item) => item.venue.toUpperCase() === current.toUpperCase())?.venue ?? available[0]?.venue ?? "")
			setStatus("")
		} catch {
			setVenues([])
			setVenue("")
			setStatus(tr("credentials.loadError"))
		}
	}, [setVenue])
	useEffect(() => {
		void load()
	}, [load])
	useEffect(() => {
		setValues({})
		setFormCheck(null)
		setMissingFields([])
	}, [venue, mode])
	const runCheck = async (targetVenue: string, targetMode: CredentialMode, formValues?: Record<string, string>) => {
		setChecking(`${targetVenue}:${targetMode}`)
		setCheckError("")
		setCheckTooSoon(false)
		try {
			return formValues
				? await callOperation<CredentialCheck>("credentials.test.unsaved", { venue: targetVenue, mode: targetMode, values: formValues })
				: await callOperation<CredentialCheck>("credentials.test", { venue: targetVenue, mode: targetMode })
		} catch (error) {
			if (error instanceof OperationError && error.code === "rate_limited") setCheckTooSoon(true)
			else setCheckError(errorMessage(error, tr("credentials.check.failed")))
			return null
		} finally {
			setChecking("")
		}
	}
	const checkSaved = async (targetVenue: string, targetMode: CredentialMode) => {
		const result = await runCheck(targetVenue, targetMode)
		if (result) setLatestChecks((current) => ({ ...current, [`${targetVenue}:${targetMode}`]: result }))
		await load()
	}
	const requiredFieldsMissing = () => {
		const missing = fields.filter((field) => field.required && !field.configured && !(values[field.field] ?? "").trim())
			.map((field) => field.field)
		setMissingFields(missing)
		if (!missing.length) return false
		setFormCheck(null)
		document.getElementById(`credential-${missing[0]}-input`)?.focus()
		return true
	}
	const checkForm = async () => {
		if (requiredFieldsMissing()) return
		setFormCheck(await runCheck(venue, mode, values))
	}
	const edit = (targetVenue: string, targetMode: CredentialMode) => {
		setVenue(targetVenue)
		setMode(targetMode)
		setSavedFieldCount(null)
		setSection("add")
	}
	const submit = async (event: FormEvent) => {
		event.preventDefault()
		if (requiredFieldsMissing()) return
		setSavedFieldCount(null)
		let result: { saved_fields?: string[] }
		try {
			result = await callOperation<{ saved_fields?: string[] }>("credentials.save", { venue, mode, values })
		} catch (error) {
			setStatus(errorMessage(error, tr("credentials.saveError")))
			return
		}
		setValues({})
		setFormCheck(null)
		setStatus("")
		setLatestChecks((current) => Object.fromEntries(Object.entries(current).filter(([key]) => key !== `${venue}:${mode}`)))
		setSavedFieldCount(result.saved_fields?.length ?? 0)
		setSection("saved")
		await checkSaved(venue, mode)  // save and test: the result shows on the saved row
	}
	const remove = async (targetVenue: string, targetMode: CredentialMode) => {
		if (!await confirm({
			title: tr("credentials.deleteTitle"),
			description: tr("credentials.deleteConfirm", { venue: targetVenue, mode: tr(`credentials.${targetMode}`) }),
			confirmLabel: tr("common.deleteAction"),
			destructive: true,
		})) return
		setDeleteError("")
		setSavedFieldCount(null)
		setDeleting(`${targetVenue}-${targetMode}`)
		try {
			await callOperation("credentials.delete", { venue: targetVenue, mode: targetMode })
			await load()
		} catch (error) {
			setDeleteError(errorMessage(error, tr("credentials.deleteError")))
		} finally {
			setDeleting("")
		}
	}
	return (
		<section className={styles.root}>
			<div className="flex flex-col items-start justify-between gap-3 min-[721px]:flex-row min-[721px]:items-end min-[721px]:gap-5">
				<div>
					<p className="eyebrow">{tr("credentials.eyebrow")}</p>
					<h2 className="m-0 text-[30px] leading-9 font-bold tracking-[-0.8px]">{tr("credentials.title")}</h2>
					<p className="mt-2 mb-0 text-xs text-muted-foreground">{tr("credentials.intro")}</p>
				</div>
				<span className="inline-flex items-center gap-2 whitespace-nowrap rounded-full bg-hover px-2.5 text-xs leading-6 text-text-secondary">
					<i className="size-2 rounded-full bg-brand" />
					{tr("credentials.localOnly")}
				</span>
			</div>
			{savedFieldCount !== null && (
				<Alert variant="success">
					<CheckCircle2 aria-hidden="true" />
					<AlertTitle>{tr("credentials.saveSuccess")}</AlertTitle>
					<AlertDescription>{tr("credentials.savedCount", { count: savedFieldCount })}</AlertDescription>
				</Alert>
			)}
			<Card className={styles.credentialsCard}>
				<Tabs
					className={styles.sectionRoot}
					value={section}
					onValueChange={(value) => setSection(value as CredentialSection)}
				>
					<div className={styles.sectionNavigation}>
						<TabsList variant="line" className={styles.sectionTabs}>
							<TabsTrigger
								aria-label={tr("credentials.savedCredentialsCount", { count: savedCredentialGroups.length })}
								className={styles.sectionTab}
								value="saved"
							>
								<ShieldCheck aria-hidden="true" />
								{tr("credentials.savedCredentials")}
								<span className={styles.sectionCount}>{savedCredentialGroups.length}</span>
							</TabsTrigger>
							<TabsTrigger className={styles.sectionTab} value="add">
								<Plus aria-hidden="true" />
								{tr("credentials.addCredentials")}
							</TabsTrigger>
						</TabsList>
					</div>
					<TabsContent value="saved">
						<div>
							<div className={styles.savedHeader}>
								<div>
									<h3>{tr("credentials.savedCredentials")}</h3>
									<p>{tr("credentials.savedCredentialsHint")}</p>
								</div>
								<LockKeyhole aria-hidden="true" />
							</div>
							{savedCredentialGroups.length > 0 ? (
								<div className={styles.savedList}>
									{deleteError && <p className={styles.deleteError} role="alert">{deleteError}</p>}
									{checkError && <p className={styles.deleteError} role="alert">{checkError}</p>}
									{checkTooSoon && <p className={styles.checkNotice} role="status">{tr("credentials.check.tooSoon")}</p>}
									{savedCredentialGroups.map((group) => {
										const key = `${group.venue}:${group.mode}`
										const check = latestChecks[key]
										return <div key={`${group.venue}-${group.mode}`}>
										<div className={styles.savedRow}>
											<div className={styles.savedIdentity}>
												<strong>{group.venue}</strong>
												<span>{tr(`credentials.${group.mode}`)}</span>
											</div>
											<div className={styles.savedFields}>
												{group.fields.map((field) => (
													<span className={styles.savedField} key={field.field}>
												{fieldLabel(group.venue, field)}
													</span>
												))}
											</div>
											<div className={styles.savedActions}>
												<span className={styles.savedState}>
													<ShieldCheck aria-hidden="true" />
													{tr("credentials.savedHidden")}
												</span>
												{!group.deleteOnly && <Button variant="outline" size="sm" disabled={Boolean(checking)}
													aria-label={tr("credentials.check.testLabel", { venue: group.venue, mode: tr(`credentials.${group.mode}`) })}
													onClick={() => void checkSaved(group.venue, group.mode)}>
													<PlugZap size={14} aria-hidden="true" />
													{checking === key ? tr("credentials.check.running") : tr("credentials.check.test")}
												</Button>}
												{!group.deleteOnly && check && check.result !== "ok" && <Button variant="outline" size="sm"
													aria-label={tr("credentials.editLabel", { venue: group.venue, mode: tr(`credentials.${group.mode}`) })}
													onClick={() => edit(group.venue, group.mode)}>
													<PencilLine size={14} aria-hidden="true" />
													{tr("credentials.edit")}
												</Button>}
												<Button variant="ghost" size="icon" disabled={Boolean(deleting)}
													aria-label={tr("credentials.deleteLabel", { venue: group.venue, mode: tr(`credentials.${group.mode}`) })}
													onClick={() => void remove(group.venue, group.mode)}>
													<Trash2 size={15} aria-hidden="true" />
												</Button>
											</div>
										</div>
										{check && <div className="px-4 pb-3"><CredentialCheckResult check={check} venue={group.venue} /></div>}
										</div>
									})}
								</div>
							) : (
								status ? <div className="runtime-empty">{status}</div>
									: <Empty art="connect" label={tr("credentials.noSavedCredentials")} />
							)}
						</div>
					</TabsContent>
					<TabsContent value="add">
						<div>
							<div className="grid grid-cols-1 items-end gap-4 p-5 min-[721px]:grid-cols-[minmax(180px,.45fr)_1fr] min-[721px]:gap-6">
								<label className="grid gap-2 text-xs font-medium text-text-secondary">
									{tr("credentials.exchange")}
									<NativeSelect value={venue} onChange={(event) => setVenue(event.target.value)}>
											{availableVenues.map((item) => (
											<NativeSelectOption key={item.venue} value={item.venue}>
												{item.venue}
											</NativeSelectOption>
										))}
									</NativeSelect>
								</label>
								<div className="grid gap-2 text-xs font-medium text-text-secondary">
									<span>{tr("credentials.environment")}</span>
									<Tabs value={mode} onValueChange={(value) => setMode(value as CredentialMode)}>
										<TabsList>
											{credentialModes.map((item) => (
												<TabsTrigger
													value={item}
													key={item}
												>
													{tr(`credentials.${item}`)}
												</TabsTrigger>
											))}
										</TabsList>
									</Tabs>
								</div>
							</div>
							<Alert className="mx-5 w-auto border-0 bg-surface-input px-4 py-3 text-xs shadow-none">
								<AlertDescription className="text-xs text-muted-foreground">
									{tr("credentials.keysHint", { mode: tr(`credentials.${mode}`) })}
								</AlertDescription>
							</Alert>
							<form onSubmit={submit}>
									{!availableVenues.length ? (
									<div className="runtime-empty">{status || tr("credentials.noVenues")}</div>
								) : fields.length ? (
									<div className="grid grid-cols-1 gap-4 px-5 py-6">
										{fields.map((field) => {
											const label = fieldLabel(venue, field)
											const fieldHint = tr(`credentials.fieldHints.${venue}.${field.field}`, { defaultValue: "" })
											const placeholder = tr("credentials.enter", { label })
											// Indexes can be pasted in the exchange's format; the backend parses them, and the UI does not convert account or key slots itself.
											const formatHint = tr(`credentials.fieldFormats.${venue.toUpperCase()}.${field.field}`, { defaultValue: "" })
											const hintId = formatHint ? `credential-${field.field}-hint` : undefined
											const missing = missingFields.includes(field.field)
											const errorId = missing ? `credential-${field.field}-error` : undefined
											const describedBy = [hintId, errorId].filter(Boolean).join(" ") || undefined
											const value = values[field.field] ?? ""
											const updateValue = (event: ChangeEvent<HTMLInputElement | HTMLTextAreaElement>) => {
												const nextValue = event.currentTarget.value
												setFormCheck(null)
												setMissingFields((current) => current.filter((name) => name !== field.field))
												setValues((current) => ({ ...current, [field.field]: nextValue }))
											}
											return (
												<label className="grid gap-2 text-xs font-medium text-foreground" key={field.field}>
													<span className="flex items-center justify-between gap-2">
														<span className="inline-flex items-center gap-0.5">
															{label}
															{field.required && <RequiredMark />}
														</span>
														<small className="text-xs font-normal text-text-disabled">
															{field.configured
																? tr("credentials.saved")
																: field.required
																	? tr("common.required")
																	: tr("common.optional")}
														</small>
													</span>
													{isMultilineCredential(field.field) ? (
														<textarea
															className={`${styles.maskedSecret} min-h-32 w-full min-w-0 resize-y rounded-[9px] border border-input bg-surface-input px-3 py-2 font-mono text-xs shadow-none outline-none transition-colors placeholder:text-muted-foreground focus-visible:border-ring focus-visible:ring-[3px] focus-visible:ring-ring/50 aria-invalid:border-negative disabled:pointer-events-none disabled:opacity-50`}
															id={`credential-${field.field}-input`}
															aria-invalid={missing}
															aria-describedby={describedBy}
															rows={6}
															spellCheck={false}
															autoComplete="off"
															placeholder={placeholder}
															value={value}
															onChange={updateValue}
														/>
													) : (
														<Input
															type={isPlainCredential(field.field) ? "text" : "password"}
															id={`credential-${field.field}-input`}
															aria-invalid={missing}
															aria-describedby={describedBy}
															spellCheck={false}
															autoComplete="off"
															placeholder={placeholder}
															value={value}
															onChange={updateValue}
														/>
													)}
													{missing && <small id={errorId} data-testid="credential-field-error" className="text-xs font-normal text-negative">
														{tr("credentials.fieldRequired", { label })}
													</small>}
													{fieldHint && <small className="text-xs font-normal leading-5 text-muted-foreground">{fieldHint}</small>}
													{formatHint && <small id={hintId} className="text-xs font-normal text-muted-foreground">
														{formatHint}
													</small>}
												</label>
											)
										})}
									</div>
								) : (
									<div className="runtime-empty">{tr("credentials.none", { mode: tr(`credentials.${mode}`) })}</div>
								)}
								{formCheck && <div className="px-5 pb-4"><CredentialCheckResult check={formCheck} venue={venue} /></div>}
								<div className="flex flex-col items-start justify-between gap-3.5 px-5 pb-5 text-xs text-muted-foreground min-[721px]:flex-row min-[721px]:items-center">
									<div className="grid gap-1">
										<p className="m-0 text-xs leading-5 text-negative">{tr("credentials.apiKeySafetyHint")}</p>
										{status && <span>{status}</span>}
										{checkError && section === "add" && <span role="alert" className="text-negative">{checkError}</span>}
										{checkTooSoon && section === "add" && <span role="status" className="text-warning">{tr("credentials.check.tooSoon")}</span>}
									</div>
									<div className="flex flex-wrap gap-2">
										<Button type="button" variant="outline" disabled={!venue || !fields.length || Boolean(checking)}
											onClick={() => void checkForm()}>
											<PlugZap size={14} />
											{checking === `${venue}:${mode}` ? tr("credentials.check.running") : tr("credentials.check.testForm")}
										</Button>
										<Button type="submit" disabled={!venue || !fields.length || Boolean(checking)}>
											<Save size={14} />
											{tr("credentials.check.saveAndTest")}
										</Button>
									</div>
								</div>
							</form>
						</div>
					</TabsContent>
				</Tabs>
			</Card>
		</section>
	)
}
