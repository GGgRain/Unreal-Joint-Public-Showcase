//Copyright 2022~2024 DevGrain. All Rights Reserved.

#include "JointDslFormat.h"
#include "JointDslLibrary.h"
#include "JointManager.h"
#include "Editor/Graph/JointEdGraph.h"
#include "Editor/Script/JointFileFormat.h"
#include "Editor/Script/JointScriptingLibrary.h"
#include "HAL/FileManager.h"
#include "HAL/PlatformTime.h"
#include "Misc/AutomationTest.h"
#include "Misc/FileHelper.h"
#include "Misc/PackageName.h"
#include "Misc/Paths.h"
#include "UObject/Package.h"

#if WITH_DEV_AUTOMATION_TESTS

namespace JointDslTests
{
	FString GetDirectory(const TCHAR* Test)
	{
		return UJointDslLibrary::NormalizePath(FPaths::ProjectDir() / TEXT("Saved/JointDslTests") / Test);
	}

	void Write(const FString& Path, const FString& Text)
	{
		FFileHelper::SaveStringToFile(Text, *Path, FFileHelper::EEncodingOptions::ForceUTF8WithoutBOM);
	}

	FString Read(const FString& Path)
	{
		FString Text;
		FFileHelper::LoadFileToString(Text, *Path);
		return Text;
	}

	FString Export(UJointManager* Manager)
	{
		FString Text;
		UJointScriptingLibrary::ExportText(Manager, FJointExportOptions(), Text);
		return Text;
	}

	UJointManager* Find(const FString& Package)
	{
		return FindObject<UJointManager>(nullptr, *(Package + TEXT(".") + FPaths::GetBaseFilename(Package)));
	}

	/** Apply a .jdsl file to the Joint manager its document names, creating it, without saving. */
	FJointScriptResult Create(const FString& Source)
	{
		FJointApplyOptions Options;
		Options.bCreateMissing = true;
		return UJointScriptingLibrary::Apply(nullptr, Source, Options);
	}

	FJointScriptResult LinkToDsl(UJointManager* Manager, const FString& Source)
	{
		FJointLinkOptions Options;
		Options.Format = UJointDslFormat::StaticClass();
		return UJointScriptingLibrary::Link(Manager, Source, Options);
	}

	void CleanUp(UJointManager* Manager, const FString& Directory)
	{
		if (Manager)
		{
			UJointScriptingLibrary::Unlink(Manager);
			UPackage* Package = Manager->GetPackage();
			const FString PackageFile = FPackageName::LongPackageNameToFilename(Package->GetName(), FPackageName::GetAssetPackageExtension());
			Manager->ClearFlags(RF_Public | RF_Standalone);
			Manager->MarkAsGarbage();
			Package->SetDirtyFlag(false);
			Package->MarkAsGarbage();
			IFileManager::Get().Delete(*PackageFile, false, true, true);
			IFileManager::Get().DeleteDirectory(*FPaths::GetPath(PackageFile), false, false);
		}

		IFileManager::Get().DeleteDirectory(*Directory, false, true);
		IFileManager::Get().DeleteDirectory(*FPaths::GetPath(Directory), false, false);
	}

	FString Describe(const FJointScriptResult& Result)
	{
		FString Text = Result.Message;
		for (const FJointScriptMessage& Message : Result.Messages) Text += TEXT(" | ") + Message.Message;
		return Text;
	}

	//The lines are node comments, so no other plugin is needed. The lines of a paragraph follow each other from start.
	FString Script(const FString& Package, const FString& Lines)
	{
		return FString::Printf(TEXT("joint %s\nobject Line(text: text):\n  $id = JN_Foundation() comment $text\n\n%s"), *Package, *Lines);
	}
}

IMPLEMENT_SIMPLE_AUTOMATION_TEST(FJointDslLinkTest, "JointDSL.Link", EAutomationTestFlags::EditorContext | EAutomationTestFlags::EngineFilter)

/** A .jdsl link: applies, reports errors where they are written, is read only, and records where each node is defined. */
bool FJointDslLinkTest::RunTest(const FString& Parameters)
{
	using namespace JointDslTests;

	const FString Directory = GetDirectory(TEXT("Link"));
	const FString Package = TEXT("/Game/JointDslTests/JM_Link");
	const FString Source = Directory / TEXT("JM_Link.jdsl");

	Write(Source, Script(Package, TEXT("hello = Line(\"Hello\")\nbye = Line(\"Bye\")\n")));

	TestTrue(TEXT("The format reads .jdsl files"), UJointFileFormat::FindFormatsForFile(Source).Contains(UJointDslFormat::StaticClass()));

	const FJointScriptResult Applied = Create(Source);
	UJointManager* Manager = Find(Package);

	if (!TestTrue(TEXT("A .jdsl file applies: ") + Describe(Applied), Applied.bSucceeded) || !TestNotNull(TEXT("Manager"), Manager))
	{
		CleanUp(Manager, Directory);
		return false;
	}

	const FString Exported = Export(Manager);
	TestTrue(TEXT("The lines are linked nodes"), Exported.Contains(TEXT("\"from\": \"hello\"")) && Exported.Contains(TEXT("\"to\": \"bye\"")));

	const FJointScriptResult Linked = LinkToDsl(Manager, Source);
	TestTrue(TEXT("Link: ") + Describe(Linked), Linked.bSucceeded);
	TestEqual(TEXT("Linked with the DSL format"), UJointScriptingLibrary::GetLink(Manager).Format.Get(), static_cast<UClass*>(UJointDslFormat::StaticClass()));
	TestEqual(TEXT("In sync after the link"), UJointScriptingLibrary::Status(Manager, FString()).State, EJointLinkState::InSync);

	//Read only because of the format: the Joint manager never writes over the file.
	const FString Before = Read(Source);
	TestFalse(TEXT("Export refuses the linked .jdsl file"), UJointScriptingLibrary::Export(Manager, FString(), FJointExportOptions()).bSucceeded);
	TestEqual(TEXT("The file is unchanged"), Read(Source), Before);

	Write(Source, Script(Package, TEXT("hello = Line(\"Hello\")\nmiddle = Line(\"Middle\")\nbye = Line(\"Bye\")\n")));
	TestEqual(TEXT("A changed file is drift"), UJointScriptingLibrary::Status(Manager, FString()).State, EJointLinkState::Drift);

	const FJointScriptResult Reapplied = UJointScriptingLibrary::Apply(Manager, FString(), FJointApplyOptions());
	TestTrue(TEXT("Apply of the link: ") + Describe(Reapplied), Reapplied.bSucceeded);
	TestTrue(TEXT("Has the new node"), Export(Manager).Contains(TEXT("\"middle\"")));

	//Node records: the file and the line that defines the node.
	const FJointNodeRecordInfo NodeRecord = UJointScriptingLibrary::GetNodeRecord(Manager, [&]()
	{
		for (const TPair<FGuid, FJointNodeRecord>& Pair : Manager->GetJointGraphAs<UJointEdGraph>()->NodeRecords)
		{
			if (Pair.Value.Id == TEXT("middle")) return Pair.Key;
		}
		return FGuid();
	}());
	TestEqual(TEXT("The origin of a created node is the .jdsl file"), NodeRecord.Origin.Format.Get(), static_cast<UClass*>(UJointDslFormat::StaticClass()));
	TestEqual(TEXT("At the line that defines it"), NodeRecord.Location.Line, 6);

	//Errors keep their position, and change nothing.
	const FString Good = Export(Manager);
	Write(Source, FString::Printf(TEXT("joint %s\n\nhello = Nothing(\"Hello\")\n"), *Package));
	const FJointScriptResult Broken = UJointScriptingLibrary::Apply(Manager, FString(), FJointApplyOptions());
	TestFalse(TEXT("A file with errors is not applied"), Broken.bSucceeded);
	TestEqual(TEXT("It is invalid input"), Broken.ErrorCode, EJointScriptErrorCode::InvalidInput);
	TestTrue(TEXT("The error has its file and line: ") + Describe(Broken), Broken.Messages.ContainsByPredicate([&Source](const FJointScriptMessage& Message)
	{
		return Message.Severity == EJointScriptMessageSeverity::Error && FPaths::IsSamePath(Message.File, Source) && Message.Line == 3;
	}));
	TestEqual(TEXT("The Joint manager is unchanged"), Export(Manager), Good);

	CleanUp(Manager, Directory);
	return true;
}

IMPLEMENT_SIMPLE_AUTOMATION_TEST(FJointDslVocabularyTest, "JointDSL.Vocabulary", EAutomationTestFlags::EditorContext | EAutomationTestFlags::EngineFilter)

/** A vocabulary is a dependency of the documents that import it, never a document. */
bool FJointDslVocabularyTest::RunTest(const FString& Parameters)
{
	using namespace JointDslTests;

	const FString Directory = GetDirectory(TEXT("Vocabulary"));
	const FString Package = TEXT("/Game/JointDslTests/JM_Vocabulary");
	const FString Source = Directory / TEXT("JM_Vocabulary.jdsl");
	const FString Vocabulary = Directory / TEXT("_dsl/vocabulary.jdsl");
	const FString VocabularyText = TEXT("object Line(text: text):\n  $id = JN_Foundation() comment \"TEXT\"\n");

	Write(Vocabulary, VocabularyText.Replace(TEXT("TEXT"), TEXT("Before"), ESearchCase::CaseSensitive));
	Write(Source, FString::Printf(TEXT("joint %s\nimport \"_dsl/vocabulary.jdsl\"\nhello = Line(\"Hello\")\n"), *Package));

	TestTrue(TEXT("A document is a document"), UJointFileFormat::IsDocumentOfAnyFormat(Source));
	TestFalse(TEXT("A vocabulary is not"), UJointFileFormat::IsDocumentOfAnyFormat(Vocabulary));
	TestFalse(TEXT("Reading a vocabulary fails"), UJointScriptingLibrary::Validate(nullptr, Vocabulary).bSucceeded);

	const FJointScriptResult Validated = UJointScriptingLibrary::Validate(nullptr, Source);
	TestTrue(TEXT("Validate: ") + Describe(Validated), Validated.bSucceeded);
	TestTrue(TEXT("The vocabulary is a dependency"), Validated.Dependencies.ContainsByPredicate([&Vocabulary](const FString& File) { return FPaths::IsSamePath(File, Vocabulary); }));

	const FJointScriptResult Applied = Create(Source);
	const TWeakObjectPtr<UJointManager> Manager = Find(Package);

	if (!TestTrue(TEXT("Applies: ") + Describe(Applied), Applied.bSucceeded) || !TestTrue(TEXT("Manager"), Manager.IsValid()))
	{
		CleanUp(Manager.Get(), Directory);
		return false;
	}

	TestTrue(TEXT("Link"), LinkToDsl(Manager.Get(), Source).bSucceeded);
	TestTrue(TEXT("Uses the vocabulary"), Export(Manager.Get()).Contains(TEXT("\"Before\"")));

	//A saved vocabulary reaches the Joint manager through the sync of Joint, which watches the dependencies of the links.
	Write(Vocabulary, VocabularyText.Replace(TEXT("TEXT"), TEXT("After"), ESearchCase::CaseSensitive));
	TestEqual(TEXT("A changed vocabulary is drift"), UJointScriptingLibrary::Status(Manager.Get(), FString()).State, EJointLinkState::Drift);

	const double StartTime = FPlatformTime::Seconds();

	ADD_LATENT_AUTOMATION_COMMAND(FFunctionLatentCommand([this, Manager, Directory, StartTime]()
	{
		const bool bApplied = Manager.IsValid() && JointDslTests::Export(Manager.Get()).Contains(TEXT("\"After\""));
		if (!bApplied && FPlatformTime::Seconds() - StartTime < 20.0) return false;

		TestTrue(TEXT("A changed vocabulary reaches the manager"), bApplied);
		JointDslTests::CleanUp(Manager.Get(), Directory);
		return true;
	}));

	return true;
}

IMPLEMENT_SIMPLE_AUTOMATION_TEST(FJointDslDecompileTest, "JointDSL.Decompile", EAutomationTestFlags::EditorContext | EAutomationTestFlags::EngineFilter)

/** Export to a new .jdsl file decompiles the Joint manager; the file applies back to the same graph. */
bool FJointDslDecompileTest::RunTest(const FString& Parameters)
{
	using namespace JointDslTests;

	const FString Directory = GetDirectory(TEXT("Decompile"));
	const FString Package = TEXT("/Game/JointDslTests/JM_Decompile");
	const FString Source = Directory / TEXT("JM_Decompile.jdsl");
	const FString Decompiled = Directory / TEXT("Out/JM_Decompile.jdsl");

	Write(Source, Script(Package, TEXT("hello = Line(\"Hello\")\nbye = Line(\"Bye\")\n")));

	const FJointScriptResult Applied = Create(Source);
	UJointManager* Manager = Find(Package);

	if (!TestTrue(TEXT("Applies: ") + Describe(Applied), Applied.bSucceeded) || !TestNotNull(TEXT("Manager"), Manager))
	{
		CleanUp(Manager, Directory);
		return false;
	}

	const FJointScriptResult Exported = UJointScriptingLibrary::Export(Manager, Decompiled, FJointExportOptions());
	TestTrue(TEXT("Export to a new .jdsl file: ") + Describe(Exported), Exported.bSucceeded);
	TestTrue(TEXT("It is DSL"), Read(Decompiled).StartsWith(TEXT("joint ") + Package));

	const FJointScriptResult Status = UJointScriptingLibrary::Status(Manager, Decompiled);
	TestEqual(TEXT("The new file holds the same graph (ids, guids, text keys): ") + Status.Plan, Status.State, EJointLinkState::InSync);

	//A .jdsl file that differs from the Joint manager is never written over, even with bOverwrite.
	FJointExportOptions Overwrite;
	Overwrite.bOverwrite = true;
	const FString Other = Script(Package, TEXT("hello = Line(\"Other\")\n"));
	Write(Decompiled, Other);
	TestFalse(TEXT("An existing .jdsl file is never written over"), UJointScriptingLibrary::Export(Manager, Decompiled, Overwrite).bSucceeded);
	TestEqual(TEXT("It is unchanged"), Read(Decompiled), Other);

	CleanUp(Manager, Directory);
	return true;
}

IMPLEMENT_SIMPLE_AUTOMATION_TEST(FJointDslNewFileTest, "JointDSL.NewFile", EAutomationTestFlags::EditorContext | EAutomationTestFlags::EngineFilter)

/** A Joint manager started from the dialogue template: the file is written, applied, linked and saved, and it is in sync. Failures leave nothing behind. */
bool FJointDslNewFileTest::RunTest(const FString& Parameters)
{
	using namespace JointDslTests;

	const FString Directory = GetDirectory(TEXT("NewFile"));
	const FString Package = TEXT("/Game/JointDslTests/JM_NewFile");
	const FString Source = Directory / TEXT("JM_NewFile.jdsl");

	TestTrue(TEXT("The dialogue template is offered"), UJointDslLibrary::GetNewFileTemplates().ContainsByPredicate([](const FJointDslTemplate& Template) { return Template.Name == TEXT("dialogue"); }));
	TestTrue(TEXT("The default file of a /Game asset is under JointScripts"),
		FPaths::IsSamePath(UJointDslLibrary::GetDefaultFile(Package), UJointScriptingLibrary::GetScriptsDirectory() / TEXT("Game/JointDslTests/JM_NewFile.jdsl")));

	const FJointScriptResult Unknown = UJointDslLibrary::CreateFile(Package, TEXT("no_such_template"), Source);
	TestFalse(TEXT("An unknown template fails"), Unknown.bSucceeded);
	TestFalse(TEXT("It writes no file"), IFileManager::Get().FileExists(*Source));
	TestNull(TEXT("And makes no asset"), Find(Package));

	const FJointScriptResult Created = UJointDslLibrary::CreateFile(Package, TEXT("dialogue"), Source);
	UJointManager* Manager = Find(Package);

	if (!TestTrue(TEXT("Create: ") + Describe(Created), Created.bSucceeded) || !TestNotNull(TEXT("Manager"), Manager))
	{
		CleanUp(Manager, Directory);
		return false;
	}

	TestTrue(TEXT("The file names the asset"), Read(Source).StartsWith(TEXT("# ")) && Read(Source).Contains(TEXT("joint ") + Package));
	const FJointFileLink Link = UJointScriptingLibrary::GetLink(Manager);
	TestTrue(TEXT("Linked to the file"), FPaths::IsSamePath(FPaths::ProjectDir() / Link.File, Source));
	TestEqual(TEXT("With the DSL format"), Link.Format.Get(), static_cast<UClass*>(UJointDslFormat::StaticClass()));
	TestFalse(TEXT("Saved"), Manager->GetPackage()->IsDirty());
	TestEqual(TEXT("In sync"), UJointScriptingLibrary::Status(Manager, FString()).State, EJointLinkState::InSync);
	TestTrue(TEXT("The line of the template is a node"), Export(Manager).Contains(TEXT("\"hello\"")));

	TestFalse(TEXT("An existing asset is refused"), UJointDslLibrary::CreateFile(Package, TEXT("dialogue"), Directory / TEXT("Other.jdsl")).bSucceeded);
	TestFalse(TEXT("An existing file is refused"), UJointDslLibrary::CreateFile(TEXT("/Game/JointDslTests/JM_NewFileOther"), TEXT("dialogue"), Source).bSucceeded);
	TestNull(TEXT("The refused asset is not made"), Find(TEXT("/Game/JointDslTests/JM_NewFileOther")));

	CleanUp(Manager, Directory);
	return true;
}

#endif
